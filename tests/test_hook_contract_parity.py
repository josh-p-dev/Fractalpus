"""Pure offline, deterministic contract-parity test suite for all Fractalpus hooks.

Covers:
1. Dynamic hook discovery & dispatcher parity (hooks/*.py vs list_hooks() vs hooks.json; no _*.py registered; at most 1 Python command per (event, matcher); get_hook_path rejects _*).
2. Zero duplicate dispatch (NC-W1: tool_output_spooled_filter.py single dispatch only via post_tool_use.py).
3. templates/codex_hooks.json static schema parity (zero || python3, zero codex_dispatch.py, explicit --event pre/post on symbol_guard_hook.py).
4. templates/codex_run_hook.py runs cleanly on benign synthetic payloads without codex_dispatch.py.
5. No-PYTHONPATH subprocess smoke tests for all discovered non-private hooks with Antigravity and Codex envelopes (<15s, no tracebacks, valid JSON or empty stdout).
6. Malformed stdin / UTF-8 BOM / args: null fuzz across all discovered non-private hooks.
7. NC-W1..W3 contract regressions (permissionDecisionReason + hookEventName, wire_lexicon_guard deny + exit 0, post_tool_use toolCall DONE.json wake-up).
8. NC-RAIL-01..05 safety & topology rails (.env read/edit/write, PowerShell bypasses, L4 launch variants, 3 dogfood false positives).
"""
from __future__ import annotations

import ast
import base64
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
HOOKS_DIR = REPO_ROOT / "hooks"
HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"
CODEX_HOOKS_JSON_PATH = REPO_ROOT / "templates" / "codex_hooks.json"
CODEX_RUN_HOOK_PATH = REPO_ROOT / "templates" / "codex_run_hook.py"

DISPATCHER_HOOKS: frozenset[str] = frozenset(
    {
        "pre_invocation_dispatcher.py",
        "pre_tool_use_dispatcher.py",
        "post_tool_use_dispatcher.py",
    }
)
REQUIRED_HOOKS_JSON_SCRIPTS: frozenset[str] = frozenset({"session_start.py"}) | DISPATCHER_HOOKS
DELEGATED_HOOKS: frozenset[str] = frozenset(
    {
        "native_hook_shim.py",
        "tool_output_spooled_filter.py",
    }
)
DISALLOWED_STANDALONE_HOOKS: frozenset[str] = frozenset(
    {
        "tool_output_spooled_filter.py",
        "wire_lexicon_guard.py",
    }
)


def _discover_non_private_hooks() -> list[str]:
    """Dynamically discover all non-private hooks/*.py files on disk."""
    return sorted(
        p.name
        for p in HOOKS_DIR.iterdir()
        if p.is_file() and p.suffix == ".py" and not p.name.startswith("_")
    )

_HOOK_CMD_RE = re.compile(r"hooks/([A-Za-z0-9_.-]+\.py)")
_CODEX_RUN_HOOK_RE = re.compile(r"['\"]([A-Za-z0-9_.-]+\.py)['\"]")
_TRACEBACK_MARKERS = ("Traceback (most recent call last):", "SyntaxError:", "IndentationError:")


def _load_module(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None, f"Cannot load {path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _iter_repo_hooks_json_entries(data: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Return list of (event_name, matcher, command) from repo hooks.json."""
    entries: list[tuple[str, str, str]] = []
    for group_cfg in data.values():
        if not isinstance(group_cfg, dict) or not group_cfg.get("enabled", True):
            continue
        for event_name, items in group_cfg.items():
            if event_name == "enabled" or not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if "command" in item:
                    entries.append((event_name, "*", str(item["command"])))
                matcher = str(item.get("matcher", "*"))
                for sub in item.get("hooks", []) or []:
                    if isinstance(sub, dict) and "command" in sub:
                        entries.append((event_name, matcher, str(sub["command"])))
    return entries


def _iter_codex_hooks_json_entries(data: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Return list of (event_name, matcher, command) from templates/codex_hooks.json."""
    entries: list[tuple[str, str, str]] = []
    hooks_root = data.get("hooks", {})
    if not isinstance(hooks_root, dict):
        return entries
    for event_name, groups in hooks_root.items():
        if not isinstance(groups, list):
            continue
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            matcher = str(grp.get("matcher", ""))
            for sub in grp.get("hooks", []) or []:
                if isinstance(sub, dict) and "command" in sub:
                    entries.append((event_name, matcher, str(sub["command"])))
    return entries


def _clean_env(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["FRACTALPUS_OPS_DIR"] = str(tmp_path / ".ops")
    env["FRACTALPUS_SHIFTS_DIR"] = str(tmp_path / "shifts")
    env["FRACTALPUS_DISABLE_JEV"] = "1"
    env["PYTHONUTF8"] = "1"
    if extra:
        env.update(extra)
    return env


def _run_hook_subprocess(
    hook_name: str,
    stdin_bytes: bytes,
    *,
    tmp_path: Path,
    extra_args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[subprocess.CompletedProcess[bytes], float]:
    script_path = HOOKS_DIR / hook_name
    cmd = [sys.executable, "-B", str(script_path), *(extra_args or [])]
    env = _clean_env(tmp_path, extra=extra_env)
    t0 = time.monotonic()
    proc = subprocess.run(
        cmd,
        input=stdin_bytes,
        capture_output=True,
        cwd=str(tmp_path),
        env=env,
        timeout=timeout,
    )
    elapsed = time.monotonic() - t0
    return proc, elapsed


def _assert_clean_stdout_json_or_empty(stdout_text: str, label: str) -> Any:
    stripped = stdout_text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"{label}: stdout is neither empty nor valid JSON: {exc}\nstdout={stdout_text!r}") from exc


def _assert_no_traceback(stderr_text: str, label: str) -> None:
    for marker in _TRACEBACK_MARKERS:
        assert marker not in stderr_text, f"{label}: Python traceback in stderr:\n{stderr_text}"


# ---------------------------------------------------------------------------
# 1. Dynamic discovery, dispatcher parity & helper rejection
# ---------------------------------------------------------------------------


def test_hooks_on_disk_match_list_hooks_dynamically() -> None:
    from fractalpus.hooks import list_hooks

    disk_hooks = set(_discover_non_private_hooks())
    assert disk_hooks, "No non-private hooks/*.py files found on disk"
    assert REQUIRED_HOOKS_JSON_SCRIPTS.issubset(disk_hooks), (
        f"Missing required hooks on disk: {sorted(REQUIRED_HOOKS_JSON_SCRIPTS - disk_hooks)}"
    )
    listed = set(list_hooks())
    assert listed == disk_hooks, (
        f"list_hooks() diverged from non-private hooks/*.py on disk.\n"
        f"  missing_from_list={sorted(disk_hooks - listed)}\n"
        f"  extra_in_list={sorted(listed - disk_hooks)}"
    )


def test_hooks_json_dispatcher_parity_and_no_private_helpers() -> None:
    disk_hooks = set(_discover_non_private_hooks())
    data = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    entries = _iter_repo_hooks_json_entries(data)
    assert entries, "hooks.json has no enabled hook entries"

    registered: set[str] = set()
    event_scripts: dict[str, set[str]] = {}
    commands_per_event_matcher: dict[tuple[str, str], list[str]] = {}
    for event, matcher, cmd in entries:
        matches = _HOOK_CMD_RE.findall(cmd.replace("\\", "/"))
        assert matches, f"hooks.json command does not reference a hooks/*.py file: {cmd!r}"
        commands_per_event_matcher.setdefault((event, matcher), []).append(cmd)
        for name in matches:
            assert not name.startswith("_"), f"Private helper {name!r} must NOT be registered in hooks.json"
            assert name in disk_hooks, f"hooks.json references non-existent hook {name!r}"
            registered.add(name)
            event_scripts.setdefault(event, set()).add(name)

    multi_cmd = {k: v for k, v in commands_per_event_matcher.items() if len(v) > 1}
    assert not multi_cmd, f"hooks.json must register at most 1 Python command per (event, matcher): {multi_cmd}"

    assert "session_start.py" in event_scripts.get("SessionStart", set()), (
        f"hooks.json SessionStart must register session_start.py; got {event_scripts.get('SessionStart')}"
    )
    assert "pre_invocation_dispatcher.py" in event_scripts.get("PreInvocation", set()), (
        f"hooks.json PreInvocation must register pre_invocation_dispatcher.py; got {event_scripts.get('PreInvocation')}"
    )
    assert "pre_tool_use_dispatcher.py" in event_scripts.get("PreToolUse", set()), (
        f"hooks.json PreToolUse must register pre_tool_use_dispatcher.py; got {event_scripts.get('PreToolUse')}"
    )
    assert "post_tool_use_dispatcher.py" in event_scripts.get("PostToolUse", set()), (
        f"hooks.json PostToolUse must register post_tool_use_dispatcher.py; got {event_scripts.get('PostToolUse')}"
    )
    assert REQUIRED_HOOKS_JSON_SCRIPTS.issubset(registered), (
        f"hooks.json missing required scripts: {sorted(REQUIRED_HOOKS_JSON_SCRIPTS - registered)}"
    )
    for forbidden in sorted(DISALLOWED_STANDALONE_HOOKS):
        assert forbidden not in registered, f"{forbidden} must NOT be registered standalone in hooks.json"


def test_get_hook_path_rejects_underscore_helpers() -> None:
    from fractalpus.hooks import get_hook_path, list_hooks

    disk_hooks = set(_discover_non_private_hooks())
    listed = set(list_hooks())
    assert listed == disk_hooks
    assert all(not name.startswith("_") for name in listed)

    for bad in ("_hook_envelope", "_hook_envelope.py", "_shell_split", "_shell_split.py", ".hidden", "../x.py"):
        with pytest.raises(ValueError):
            get_hook_path(bad)

    valid = get_hook_path("post_tool_use")
    assert valid.name == "post_tool_use.py"
    assert valid.is_file()


# ---------------------------------------------------------------------------
# 2. Zero duplicate dispatch (NC-W1)
# ---------------------------------------------------------------------------


def test_nc_w1_single_dispatch_for_tool_output_spooled_filter() -> None:
    data = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    entries = _iter_repo_hooks_json_entries(data)
    for event, matcher, cmd in entries:
        assert "tool_output_spooled_filter" not in cmd, (
            f"NC-W1 violation: tool_output_spooled_filter registered standalone on ({event}, {matcher}): {cmd}"
        )

    # Confirm post_tool_use.py delegates to tool_output_spooled_filter exactly via its optional dispatcher.
    post_src = (HOOKS_DIR / "post_tool_use.py").read_text(encoding="utf-8")
    tree = ast.parse(post_src)
    delegates = any(
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "tool_output_spooled_filter" in node.value
        for node in ast.walk(tree)
    )
    assert delegates, "post_tool_use.py must delegate to tool_output_spooled_filter"

    # Confirm no OTHER hook references tool_output_spooled_filter.py via code.
    other_callers: list[str] = []
    for hook_name in set(_discover_non_private_hooks()) - {"post_tool_use.py", "tool_output_spooled_filter.py"}:
        src = (HOOKS_DIR / hook_name).read_text(encoding="utf-8")
        if "tool_output_spooled_filter" in src:
            other_callers.append(hook_name)
    assert not other_callers, f"Unexpected extra callers of tool_output_spooled_filter: {other_callers}"


def test_no_duplicate_event_matcher_command_in_hooks_json() -> None:
    data = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    entries = _iter_repo_hooks_json_entries(data)
    seen: set[tuple[str, str, str]] = set()
    dups: list[tuple[str, str, str]] = []
    for key in entries:
        if key in seen:
            dups.append(key)
        seen.add(key)
    assert not dups, f"Duplicate (event, matcher, command) entries in hooks.json: {dups}"


# ---------------------------------------------------------------------------
# 3. templates/codex_hooks.json static 10-hook schema parity
# ---------------------------------------------------------------------------


def test_codex_hooks_json_static_schema_parity() -> None:
    raw = CODEX_HOOKS_JSON_PATH.read_text(encoding="utf-8")
    assert "|| python3" not in raw, "templates/codex_hooks.json must not contain '|| python3'"
    assert "codex_dispatch.py" not in raw, "templates/codex_hooks.json must not reference codex_dispatch.py"

    data = json.loads(raw)
    assert isinstance(data, dict)

    delegated = data.get("_delegated_hooks")
    assert isinstance(delegated, dict), "templates/codex_hooks.json must document _delegated_hooks"
    assert "tool_output_spooled_filter.py" in delegated
    assert "post_tool_use.py" in str(delegated["tool_output_spooled_filter.py"])

    entries = _iter_codex_hooks_json_entries(data)
    registered: set[str] = set()
    symbol_events: dict[str, str] = {}
    for event_name, matcher, cmd in entries:
        assert "tool_output_spooled_filter" not in cmd, (
            f"NC-W1 violation in codex_hooks.json: standalone tool_output_spooled_filter on ({event_name}, {matcher})"
        )
        matches = [m for m in _CODEX_RUN_HOOK_RE.findall(cmd) if m != "run_hook.py"]
        assert matches, f"No target hook script found in codex_hooks.json command: {cmd!r}"
        for name in matches:
            assert not name.startswith("_"), f"Private helper {name!r} registered in codex_hooks.json"
            registered.add(name)
            if name == "symbol_guard_hook.py":
                if event_name == "PreToolUse":
                    assert "'--event','pre'" in cmd or "--event pre" in cmd, (
                        f"symbol_guard_hook.py PreToolUse missing explicit --event pre: {cmd}"
                    )
                    symbol_events["pre"] = cmd
                elif event_name == "PostToolUse":
                    assert "'--event','post'" in cmd or "--event post" in cmd, (
                        f"symbol_guard_hook.py PostToolUse missing explicit --event post: {cmd}"
                    )
                    symbol_events["post"] = cmd

    expected_codex_hooks = set(_discover_non_private_hooks()) - DISPATCHER_HOOKS - DELEGATED_HOOKS
    assert registered == expected_codex_hooks, (
        f"codex_hooks.json registered set mismatch.\n"
        f"  missing={sorted(expected_codex_hooks - registered)}\n"
        f"  extra={sorted(registered - expected_codex_hooks)}"
    )
    assert {"pre", "post"}.issubset(symbol_events), (
        f"codex_hooks.json must wire symbol_guard_hook.py with both --event pre and --event post: {symbol_events}"
    )


# ---------------------------------------------------------------------------
# 4. templates/codex_run_hook.py benign execution without codex_dispatch.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hook_name,extra_args,payload",
    [
        (
            "guard_universal_safety.py",
            [],
            {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "echo ok"}, "session_id": "s1"},
        ),
        (
            "post_tool_use.py",
            [],
            {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "echo ok"}, "tool_response": "ok", "session_id": "s1"},
        ),
        (
            "symbol_guard_hook.py",
            ["--event", "pre"],
            {"hook_event_name": "PreToolUse", "tool_name": "Edit", "tool_input": {"file_path": "a.py"}, "session_id": "s1"},
        ),
    ],
)
def test_codex_run_hook_executes_benign_payloads(
    tmp_path: Path,
    hook_name: str,
    extra_args: list[str],
    payload: dict[str, Any],
) -> None:
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    runner = codex_dir / "run_hook.py"
    runner.write_text(CODEX_RUN_HOOK_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    assert "codex_dispatch" not in runner.read_text(encoding="utf-8")

    env = _clean_env(tmp_path, extra={"FRACTALPUS_ROOT": str(REPO_ROOT)})
    proc = subprocess.run(
        [sys.executable, "-B", str(runner), hook_name, *extra_args],
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        cwd=str(tmp_path),
        env=env,
        timeout=5.0,
    )
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    stdout_text = proc.stdout.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"codex_run_hook failed for {hook_name}: rc={proc.returncode} stderr={stderr_text}"
    _assert_no_traceback(stderr_text, f"codex_run_hook:{hook_name}")
    _assert_clean_stdout_json_or_empty(stdout_text, f"codex_run_hook:{hook_name}")


def test_codex_run_hook_fails_closed_on_missing_guard_hook(tmp_path: Path) -> None:
    # Point FRACTALPUS_ROOT at an empty directory and check FAIL_CLOSED behavior via helper.
    mod = _load_module(CODEX_RUN_HOOK_PATH, "_test_codex_run_hook")
    assert "guard_universal_safety.py" in mod.FAIL_CLOSED_HOOKS
    assert "fractal_topology_guard.py" in mod.FAIL_CLOSED_HOOKS
    assert "shift_staleness_guard.py" in mod.FAIL_CLOSED_HOOKS
    assert "wire_lexicon_guard.py" in mod.FAIL_CLOSED_HOOKS


# ---------------------------------------------------------------------------
# 5. No-PYTHONPATH subprocess smoke test across ALL discovered hooks
# ---------------------------------------------------------------------------


_ALL_HOOKS_SORTED = _discover_non_private_hooks()


@pytest.mark.parametrize("hook_name", _ALL_HOOKS_SORTED)
@pytest.mark.parametrize("envelope_kind", ["antigravity", "codex"])
def test_no_pythonpath_subprocess_smoke_all_hooks(
    tmp_path: Path,
    hook_name: str,
    envelope_kind: str,
) -> None:
    if envelope_kind == "antigravity":
        payload: dict[str, Any] = {
            "conversationId": "conv-parity-smoke-1",
            "cwd": str(tmp_path),
            "workspacePaths": [str(tmp_path)],
            "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hello"}},
            "toolResult": {"output": "hello\n"},
        }
    else:
        payload = {
            "hook_event_name": (
                "PostToolUse"
                if hook_name in ("post_tool_use.py", "post_tool_use_dispatcher.py", "tool_output_spooled_filter.py")
                else "PreToolUse"
            ),
            "session_id": "sess-parity-smoke-1",
            "cwd": str(tmp_path),
            "tool_name": "Bash",
            "tool_input": {"command": "echo hello"},
            "tool_response": "hello\n",
        }

    extra_args = ["--event", "pre"] if hook_name == "symbol_guard_hook.py" else []
    proc, elapsed = _run_hook_subprocess(
        hook_name,
        json.dumps(payload).encode("utf-8"),
        tmp_path=tmp_path,
        extra_args=extra_args,
        timeout=15.0,
    )
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    stdout_text = proc.stdout.decode("utf-8", errors="replace")
    label = f"{hook_name}[{envelope_kind}]"
    assert elapsed < 15.0, f"{label}: exceeded 15s runtime ({elapsed:.2f}s)"
    assert proc.returncode == 0, f"{label}: unexpected exit code {proc.returncode}; stderr={stderr_text}"
    _assert_no_traceback(stderr_text, label)
    _assert_clean_stdout_json_or_empty(stdout_text, label)


def test_fractal_topology_guard_lazy_import_and_fail_closed_smoke(tmp_path: Path) -> None:
    """Issue #1819: fractal_topology_guard must not eagerly import heavy script modules at load time."""
    hook_path = HOOKS_DIR / "fractal_topology_guard.py"
    probe = (
        "import importlib.util, json, sys\n"
        f"spec = importlib.util.spec_from_file_location('_lazy_topo_probe', {str(hook_path)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['_lazy_topo_probe'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "before = {\n"
        "    'pcp_in_sys': 'pcp_engine' in sys.modules,\n"
        "    'cfg_in_sys': 'config_loader' in sys.modules,\n"
        "    'pcp_in_dict': 'pcp_engine' in mod.__dict__,\n"
        "    'cfg_in_dict': 'config_loader' in mod.__dict__,\n"
        "}\n"
        "cfg = mod.config_loader\n"
        "pcp = mod.pcp_engine\n"
        "after = {\n"
        "    'cfg_callable': callable(getattr(cfg, 'load_config', None)),\n"
        "    'pcp_callable': callable(getattr(pcp, 'resolve_shift_card', None)),\n"
        "    'cfg_cached': mod._get_config_loader() is cfg,\n"
        "    'pcp_cached': mod._get_pcp_engine() is pcp,\n"
        "}\n"
        "print(json.dumps({'before': before, 'after': after}))\n"
    )
    env = _clean_env(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        capture_output=True,
        cwd=str(tmp_path),
        env=env,
        timeout=15.0,
    )
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    stdout_text = proc.stdout.decode("utf-8", errors="replace")
    _assert_no_traceback(stderr_text, "fractal_topology_guard[lazy_probe]")
    assert proc.returncode == 0, f"lazy_probe failed: rc={proc.returncode}; stderr={stderr_text}"
    result = _assert_clean_stdout_json_or_empty(stdout_text, "fractal_topology_guard[lazy_probe]")
    assert isinstance(result, dict)
    assert result["before"] == {
        "pcp_in_sys": False,
        "cfg_in_sys": False,
        "pcp_in_dict": False,
        "cfg_in_dict": False,
    }, f"fractal_topology_guard eagerly imported script modules: {result}"
    assert result["after"] == {
        "cfg_callable": True,
        "pcp_callable": True,
        "cfg_cached": True,
        "pcp_cached": True,
    }, f"Lazy module __getattr__ compatibility check failed: {result}"

    # Empty stdin completes cleanly with exit 0 and empty/valid JSON stdout under PYTHONPATH="".
    empty_proc, empty_elapsed = _run_hook_subprocess(
        "fractal_topology_guard.py",
        b"",
        tmp_path=tmp_path,
        timeout=15.0,
    )
    empty_stderr = empty_proc.stderr.decode("utf-8", errors="replace")
    empty_stdout = empty_proc.stdout.decode("utf-8", errors="replace")
    assert empty_elapsed < 15.0
    assert empty_proc.returncode == 0, f"empty stdin failed: stderr={empty_stderr}"
    _assert_no_traceback(empty_stderr, "fractal_topology_guard[empty]")
    _assert_clean_stdout_json_or_empty(empty_stdout, "fractal_topology_guard[empty]")

    # Malformed JSON must still fail closed with an explicit deny decision.
    bad_proc, bad_elapsed = _run_hook_subprocess(
        "fractal_topology_guard.py",
        b"{not-valid-json",
        tmp_path=tmp_path,
        timeout=15.0,
    )
    bad_stderr = bad_proc.stderr.decode("utf-8", errors="replace")
    bad_stdout = bad_proc.stdout.decode("utf-8", errors="replace")
    assert bad_elapsed < 15.0
    assert bad_proc.returncode == 0, f"malformed JSON crashed: stderr={bad_stderr}"
    _assert_no_traceback(bad_stderr, "fractal_topology_guard[malformed]")
    parsed_bad = _assert_clean_stdout_json_or_empty(bad_stdout, "fractal_topology_guard[malformed]")
    assert isinstance(parsed_bad, dict), f"Expected fail-closed deny JSON, got: {parsed_bad!r}"
    hso = parsed_bad.get("hookSpecificOutput") if isinstance(parsed_bad.get("hookSpecificOutput"), dict) else {}
    decision = parsed_bad.get("decision") or hso.get("permissionDecision")
    assert decision == "deny", f"Expected fail-closed deny on malformed JSON, got: {parsed_bad!r}"


# ---------------------------------------------------------------------------
# 6. Malformed stdin / UTF-8 BOM / args: null fuzz across ALL discovered hooks
# ---------------------------------------------------------------------------


_FUZZ_INPUTS: list[tuple[str, bytes]] = [
    ("invalid_json", b"{not-json"),
    ("empty", b""),
    ("utf8_bom_empty_obj", "\ufeff{}".encode("utf-8")),
    ("args_null", json.dumps({"toolCall": {"name": "run_command", "args": None}}).encode("utf-8")),
]


@pytest.mark.parametrize("hook_name", _ALL_HOOKS_SORTED)
@pytest.mark.parametrize("fuzz_name,fuzz_bytes", _FUZZ_INPUTS)
def test_malformed_stdin_fuzz_all_hooks(
    tmp_path: Path,
    hook_name: str,
    fuzz_name: str,
    fuzz_bytes: bytes,
) -> None:
    proc, elapsed = _run_hook_subprocess(hook_name, fuzz_bytes, tmp_path=tmp_path, timeout=15.0)
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    stdout_text = proc.stdout.decode("utf-8", errors="replace")
    label = f"{hook_name}[fuzz:{fuzz_name}]"
    assert elapsed < 15.0, f"{label}: exceeded 15s ({elapsed:.2f}s)"
    assert proc.returncode == 0, f"{label}: crashed rc={proc.returncode}; stderr={stderr_text}"
    _assert_no_traceback(stderr_text, label)
    _assert_clean_stdout_json_or_empty(stdout_text, label)


# ---------------------------------------------------------------------------
# 7. NC-W3 envelope parity checks
# ---------------------------------------------------------------------------


def test_nc_w3_shift_staleness_guard_emits_permission_decision_reason(tmp_path: Path) -> None:
    mod = _load_module(HOOKS_DIR / "shift_staleness_guard.py", "_test_shift_staleness_guard")
    # Trigger RED staleness via a high initialNumSteps on a Codex PreToolUse payload.
    tr_path = tmp_path / "transcript.jsonl"
    tr_path.write_text("", encoding="utf-8")
    payload = {
        "hook_event_name": "PreToolUse",
        "codex": True,
        "session_id": "s-red-1",
        "cwd": str(tmp_path),
        "transcript_path": str(tr_path),
        "initialNumSteps": 99999,
        "tool_name": "Edit",
        "tool_input": {"file_path": str(tmp_path / "src" / "app.py")},
    }
    resp = mod.handle_pre_tool_use(payload)
    assert resp.get("decision") == "deny", f"Expected deny at RED staleness, got: {resp}"
    hso = resp.get("hookSpecificOutput")
    assert isinstance(hso, dict), f"Missing hookSpecificOutput in Codex deny response: {resp}"
    assert hso.get("hookEventName") == "PreToolUse"
    assert "permissionDecisionReason" in hso and hso["permissionDecisionReason"]
    assert "permissionReason" not in hso, f"Legacy typo permissionReason present: {hso}"


def test_nc_w3_wire_lexicon_guard_emits_deny_exit_0(tmp_path: Path) -> None:
    payload = {
        "toolCall": {
            "name": "send_message",
            "args": {
                "recipient": "l2-worker",
                "message": "Hello teammate, could you please check the status of the pull request whenever you have a moment?",
            },
        },
        "conversationId": "conv-wire-test",
        "cwd": str(tmp_path),
    }
    proc, _elapsed = _run_hook_subprocess(
        "wire_lexicon_guard.py",
        json.dumps(payload).encode("utf-8"),
        tmp_path=tmp_path,
        extra_env={"FRACTALPUS_WIRE_ENFORCE": "strict"},
    )
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    stdout_text = proc.stdout.decode("utf-8", errors="replace")
    _assert_no_traceback(stderr_text, "wire_lexicon_guard")
    assert proc.returncode == 0, f"wire_lexicon_guard must exit 0 (not 2), got rc={proc.returncode}"
    parsed = _assert_clean_stdout_json_or_empty(stdout_text, "wire_lexicon_guard")
    assert isinstance(parsed, dict), f"Expected JSON dict from wire_lexicon_guard strict deny, got {parsed!r}"
    assert parsed.get("decision") == "deny", f"Expected decision='deny' (not 'block'), got {parsed}"
    assert parsed.get("decision") != "block"


def test_nc_w3_post_tool_use_extracts_toolcall_for_done_json_wakeup(tmp_path: Path) -> None:
    mod = _load_module(HOOKS_DIR / "post_tool_use.py", "_test_post_tool_use")
    done_dir = tmp_path / "shifts" / "l3_slot_1"
    done_dir.mkdir(parents=True, exist_ok=True)
    done_path = done_dir / "DONE.json"
    done_path.write_text(
        json.dumps(
            {
                "slot": "l3_slot_1",
                "level": "L3",
                "role": "builder",
                "status": "completed",
                "conversation_id": "child-cid-1",
                "parent_conversation_id": "parent-cid-99",
            }
        ),
        encoding="utf-8",
    )
    notified: list[tuple[str, str]] = []
    payload = {
        "conversationId": "child-cid-1",
        "cwd": str(tmp_path),
        "toolCall": {
            "name": "write_file",
            "args": {"Path": str(done_path)},
        },
        "toolResult": {"ok": True},
    }
    fired = mod.handle_post_tool_use(payload, notify_fn=lambda cid, msg: notified.append((cid, msg)))
    assert fired is True, "post_tool_use.py failed to wake parent from Antigravity toolCall DONE.json payload"
    assert len(notified) == 1
    assert notified[0][0] == "parent-cid-99"
    assert "[DONE]" in notified[0][1]


# ---------------------------------------------------------------------------
# 8. NC-RAIL-01..05 safety & topology rails + 3 dogfood false positives
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool_name", ["read_file", "edit_file", "write_file"])
def test_rail_env_blocked_on_file_tools(tmp_path: Path, tool_name: str) -> None:
    cfg = tmp_path / "fractalpus.config.json"
    cfg.write_text(json.dumps({"safety_rails": {"forbidden_path_patterns": ["\\.env$"]}}), encoding="utf-8")
    guard = _load_module(HOOKS_DIR / "guard_universal_safety.py", "_test_guard_safety")
    env_mod = _load_module(HOOKS_DIR / "_hook_envelope.py", "_test_hook_envelope")
    event = env_mod.parse_hook_event(
        {"cwd": str(tmp_path), "toolCall": {"name": tool_name, "args": {"Path": str(tmp_path / ".env")}}},
        default_event=env_mod.EventType.PRE_TOOL_USE,
    )
    res = guard._evaluate_hook_event(event)
    assert res.get("decision") == "deny", f".env must be blocked on {tool_name}: {res}"


@pytest.mark.parametrize(
    "cmd",
    [
        'pwsh -c "Remove-Item -Path C:\\repo\\_wt -Recurse"',
        "ri C:\\repo\\_wt -r -fo",
        'iex "git push origin main"',
        "powershell -EncodedCommand NOT_VALID_BASE64!!!",
        '& "git" push --force origin feat/x',
    ],
)
def test_rail_powershell_and_call_operator_bypasses_blocked(tmp_path: Path, cmd: str) -> None:
    guard = _load_module(HOOKS_DIR / "guard_universal_safety.py", "_test_guard_safety")
    res = guard.evaluate_command(cmd, cwd=str(tmp_path))
    assert res.get("decision") == "deny", f"Command must be blocked: {cmd!r} -> {res}"


@pytest.mark.parametrize(
    "cmd",
    [
        '& "fractalpus" bus launch-one --level L4',
        "fractalpus bus launch-one '--level' 'L4'",
    ],
)
def test_rail_l4_launch_variants_blocked(tmp_path: Path, cmd: str) -> None:
    topo = _load_module(HOOKS_DIR / "fractal_topology_guard.py", "_test_topology_guard")
    res = topo._detect_forbidden_depth_launch(cmd)
    assert res is not None, f"L4 launch bypass NOT caught: {cmd!r}"


def test_rail_dogfood_false_positives_allowed(tmp_path: Path) -> None:
    topo = _load_module(HOOKS_DIR / "fractal_topology_guard.py", "_test_topology_guard")
    ws_root = tmp_path / "repo"
    ops_dir = tmp_path / "ops_runtime"
    ws_root.mkdir(parents=True, exist_ok=True)
    ops_dir.mkdir(parents=True, exist_ok=True)

    # 1. i>=0 comparison inside quoted python -c
    bad1 = topo._detect_shell_file_write_bypass('python -c "print(i>=0)"', [], ws_root, allowed_dirs=[ops_dir])
    assert bad1 is None, f"False positive on i>=0: {bad1}"

    # 2. Set-Content -Encoding UTF8 targeting allowed ops_runtime_dir (not mistaking UTF8 for path)
    target_note = ops_dir / "note.txt"
    bad2 = topo._detect_shell_file_write_bypass(
        f'Set-Content -Encoding UTF8 -Path "{target_note}" -Value "ok"',
        [],
        ws_root,
        allowed_dirs=[ops_dir],
    )
    assert bad2 is None, f"False positive on Set-Content -Encoding UTF8: {bad2}"

    # 3. Inline python write strictly inside ops_runtime_dir
    out_file = ops_dir / "receipt.json"
    inline_cmd = f"python -c \"from pathlib import Path; Path(r'{out_file}').write_text('ok', encoding='utf-8')\""
    bad3 = topo._detect_shell_file_write_bypass(inline_cmd, [], ws_root, allowed_dirs=[ops_dir])
    assert bad3 is None, f"False positive on inline python write to ops_runtime_dir: {bad3}"


# ---------------------------------------------------------------------------
# 9. P1-2..5 and P2-1..3 regression tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool_input",
    [
        {"patch": "*** Begin Patch\n*** Update File: .env\n@@\n-A=1\n+A=2\n*** End Patch\n"},
        {"input": "*** Begin Patch\n*** Add File: config/.env.local\n+A=1\n*** End Patch\n"},
        {"raw_input": "*** Begin Patch\n*** Delete File: .env\n*** End Patch\n"},
        {"patch": "*** Begin Patch\n*** Update File: src/safe.py\n*** Move to: .env.local\n*** End Patch\n"},
        {"file_path": ".env"},
        {"file_path": "config/.env.local"},
    ],
)
def test_p1_2_apply_patch_forbidden_paths_blocked(tmp_path: Path, tool_input: dict[str, Any]) -> None:
    cfg = tmp_path / "fractalpus.config.json"
    cfg.write_text(
        json.dumps({"safety_rails": {"forbidden_path_patterns": ["\\.env(?:\\.local)?$"]}}),
        encoding="utf-8",
    )
    guard = _load_module(HOOKS_DIR / "guard_universal_safety.py", "_test_guard_safety")
    env_mod = _load_module(HOOKS_DIR / "_hook_envelope.py", "_test_hook_envelope")
    event = env_mod.parse_hook_event(
        {
            "hook_event_name": "PreToolUse",
            "codex": True,
            "cwd": str(tmp_path),
            "tool_name": "apply_patch",
            "tool_input": tool_input,
        },
        default_event=env_mod.EventType.PRE_TOOL_USE,
    )
    res = guard._evaluate_hook_event(event)
    assert res.get("decision") == "deny", f"apply_patch forbidden target must be denied: {tool_input!r} -> {res}"


def test_p1_2_apply_patch_safe_path_allowed(tmp_path: Path) -> None:
    cfg = tmp_path / "fractalpus.config.json"
    cfg.write_text(
        json.dumps({"safety_rails": {"forbidden_path_patterns": ["\\.env(?:\\.local)?$"]}}),
        encoding="utf-8",
    )
    guard = _load_module(HOOKS_DIR / "guard_universal_safety.py", "_test_guard_safety")
    env_mod = _load_module(HOOKS_DIR / "_hook_envelope.py", "_test_hook_envelope")
    event = env_mod.parse_hook_event(
        {
            "hook_event_name": "PreToolUse",
            "codex": True,
            "cwd": str(tmp_path),
            "tool_name": "apply_patch",
            "tool_input": {"patch": "*** Begin Patch\n*** Update File: src/app.py\n@@\n-x=1\n+x=2\n*** End Patch\n"},
        },
        default_event=env_mod.EventType.PRE_TOOL_USE,
    )
    res = guard._evaluate_hook_event(event)
    assert res.get("decision") != "deny", f"Safe apply_patch must be allowed: {res}"


def test_p1_3_codex_hooks_guard_matcher_includes_read_and_apply_patch() -> None:
    raw = CODEX_HOOKS_JSON_PATH.read_text(encoding="utf-8")
    assert "|| python3" not in raw
    assert "codex_dispatch.py" not in raw

    data = json.loads(raw)
    guard_matchers = [
        matcher
        for event_name, matcher, cmd in _iter_codex_hooks_json_entries(data)
        if event_name == "PreToolUse" and "guard_universal_safety.py" in cmd
    ]
    assert guard_matchers, "Missing PreToolUse entry for guard_universal_safety.py in templates/codex_hooks.json"
    for matcher in guard_matchers:
        tokens = set(matcher.split("|"))
        assert "Read" in tokens, f"guard_universal_safety.py matcher missing Read: {matcher!r}"
        assert "apply_patch" in tokens, f"guard_universal_safety.py matcher missing apply_patch: {matcher!r}"


@pytest.mark.parametrize(
    "cmd",
    [
        "$(git push --force origin main)",
        r"Write-Output $(Remove-Item -Path C:\repo\_wt -Recurse)",
        "echo $(Stop-Process -Name python -Force)",
        "(git push --force origin main)",
        "& { git push --force origin main }",
        "powershell -Command { git push --force origin main }",
    ],
)
def test_p1_4_powershell_subexpression_grouping_scriptblock_blocked(tmp_path: Path, cmd: str) -> None:
    guard = _load_module(HOOKS_DIR / "guard_universal_safety.py", "_test_guard_safety")
    res = guard.evaluate_command(cmd, cwd=str(tmp_path))
    assert res.get("decision") == "deny", f"PowerShell bypass must be blocked: {cmd!r} -> {res}"


@pytest.mark.parametrize(
    "cmd",
    [
        'iex("git push --force origin main")',
        'Invoke-Expression("git push --force origin main")',
    ],
)
def test_p1_5_iex_paren_syntax_blocked(tmp_path: Path, cmd: str) -> None:
    guard = _load_module(HOOKS_DIR / "guard_universal_safety.py", "_test_guard_safety")
    res = guard.evaluate_command(cmd, cwd=str(tmp_path))
    assert res.get("decision") == "deny", f"iex(...) bypass must be blocked: {cmd!r} -> {res}"


@pytest.mark.parametrize(
    "cmd",
    [
        "powershell -enco ZWNobyBvaw==",
        f'pwsh -ec {base64.b64encode("echo ok".encode("utf-8")).decode("ascii")}',
    ],
)
def test_p2_1_abbreviated_encoded_flags_blocked(tmp_path: Path, cmd: str) -> None:
    guard = _load_module(HOOKS_DIR / "guard_universal_safety.py", "_test_guard_safety")
    res = guard.evaluate_command(cmd, cwd=str(tmp_path))
    assert res.get("decision") == "deny", f"Abbreviated encoded flag must be blocked: {cmd!r} -> {res}"


@pytest.mark.parametrize(
    "cmd",
    [
        'g"i"t push --force origin main',
        r'Remove-"Item" -Path C:\repo\_wt -Recurse',
    ],
)
def test_p2_2_mid_token_quote_splitting_blocked(tmp_path: Path, cmd: str) -> None:
    guard = _load_module(HOOKS_DIR / "guard_universal_safety.py", "_test_guard_safety")
    res = guard.evaluate_command(cmd, cwd=str(tmp_path))
    assert res.get("decision") == "deny", f"Mid-token quote split must be blocked: {cmd!r} -> {res}"


def test_p2_3_cmd_double_quoted_payload_blocked(tmp_path: Path) -> None:
    guard = _load_module(HOOKS_DIR / "guard_universal_safety.py", "_test_guard_safety")
    res = guard.evaluate_command('cmd /c ""git push --force origin main""', cwd=str(tmp_path))
    assert res.get("decision") == "deny", f"cmd /c double-quoted payload must be blocked: {res}"


# ---------------------------------------------------------------------------
# 10. Lane 1A defect regressions (DEFECT-1, DEFECT-2, DEFECT-4, DEFECT-6)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload_text",
    ["x" * 60000, "a/" * 30000],
    ids=["x_60k", "a_slash_30k"],
)
def test_defect_1_extract_deterministic_receipts_no_redos(payload_text: str) -> None:
    mod = _load_module(HOOKS_DIR / "tool_output_spooled_filter.py", "_test_tool_output_spooled_filter")
    t0 = time.monotonic()
    receipts = mod.extract_deterministic_receipts(payload_text)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert elapsed_ms < 500.0, f"ReDoS regression: took {elapsed_ms:.1f}ms for len={len(payload_text)}"
    assert receipts["file_paths"] == [], f"Expected empty file_paths, got {receipts['file_paths']!r}"


@pytest.mark.parametrize(
    "case_name,payload",
    [
        (
            "antigravity_12kb",
            {
                "conversationId": "conv-defect2-12k",
                "cwd": ".",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "echo test"}},
                "toolResult": {"output": "A" * 12288},
            },
        ),
        (
            "antigravity_20kb_spool",
            {
                "conversationId": "conv-defect2-20k",
                "cwd": ".",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "echo test"}},
                "toolResult": {"output": "B" * 20480},
            },
        ),
        (
            "claude_flat_20kb_spool",
            {
                "hook_event_name": "PostToolUse",
                "session_id": "sess-defect2-20k",
                "tool_name": "Bash",
                "tool_input": {"command": "echo test"},
                "tool_response": "C" * 20480,
            },
        ),
    ],
)
def test_defect_2_post_tool_use_json_envelope(
    tmp_path: Path,
    case_name: str,
    payload: dict[str, Any],
) -> None:
    proc, _elapsed = _run_hook_subprocess(
        "post_tool_use.py",
        json.dumps(payload).encode("utf-8"),
        tmp_path=tmp_path,
        timeout=5.0,
    )
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    stdout_text = proc.stdout.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"{case_name}: expected exit 0, got {proc.returncode}; stderr={stderr_text}"
    _assert_no_traceback(stderr_text, f"post_tool_use[{case_name}]")
    _assert_clean_stdout_json_or_empty(stdout_text, f"post_tool_use[{case_name}]")


def test_defect_4_fractal_topology_guard_deny_message() -> None:
    src = (HOOKS_DIR / "fractal_topology_guard.py").read_text(encoding="utf-8")
    assert "L2 owns intra-L2" not in src


@pytest.mark.parametrize(
    "cmd",
    [
        "rm -rf /",
        "rm -rf /*",
        "rm -rf ~",
        "rm -rf ~/*",
        "rm -fr /",
        "rm -r -f /",
        "rm --recursive --force /",
        "rm -rf $HOME",
        "rm -rf $HOME/*",
    ],
)
def test_defect_6_guard_universal_safety_blocks_root_home_wipe(tmp_path: Path, cmd: str) -> None:
    guard = _load_module(HOOKS_DIR / "guard_universal_safety.py", "_test_guard_safety")
    env_mod = _load_module(HOOKS_DIR / "_hook_envelope.py", "_test_hook_envelope")
    event = env_mod.parse_hook_event(
        {
            "cwd": str(tmp_path),
            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
        },
        default_event=env_mod.EventType.PRE_TOOL_USE,
    )
    res = guard._evaluate_hook_event(event)
    assert res.get("decision") == "deny", f"Root/home wipe must be denied: {cmd!r} -> {res}"


@pytest.mark.parametrize("cmd", ["rm -rf ./build", "rm -rf /tmp/foo"])
def test_defect_6_guard_universal_safety_allows_scoped_rm(tmp_path: Path, cmd: str) -> None:
    guard = _load_module(HOOKS_DIR / "guard_universal_safety.py", "_test_guard_safety")
    env_mod = _load_module(HOOKS_DIR / "_hook_envelope.py", "_test_hook_envelope")
    event = env_mod.parse_hook_event(
        {
            "cwd": str(tmp_path),
            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
        },
        default_event=env_mod.EventType.PRE_TOOL_USE,
    )
    res = guard._evaluate_hook_event(event)
    assert res.get("decision") != "deny", f"Scoped rm must be allowed: {cmd!r} -> {res}"


# ---------------------------------------------------------------------------
# 11. Standalone plugin layout (no fractalpus/ package) regressions (#2018)
# ---------------------------------------------------------------------------


def test_standalone_plugin_layout_loads_jev_tile_search_without_fractalpus_pkg(
    tmp_path: Path,
) -> None:
    """Standalone plugin copy (hooks/, scripts/, fractalpus.config.json, NO fractalpus/)
    must load jev_tile_search cleanly and never emit jev_tile_search_unavailable on >16KB payloads.
    """
    import shutil

    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "hooks", plugin_dir / "hooks")
    shutil.copytree(REPO_ROOT / "scripts", plugin_dir / "scripts")
    cfg_src = REPO_ROOT / "fractalpus.config.json"
    if cfg_src.is_file():
        shutil.copy2(cfg_src, plugin_dir / "fractalpus.config.json")
    assert not (plugin_dir / "fractalpus").exists()

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    probe = (
        "import importlib.util, json, sys\n"
        f"sys.path[:] = [p for p in sys.path if {str(REPO_ROOT)!r}.lower() not in p.lower()]\n"
        "for k in list(sys.modules):\n"
        "    if k == 'fractalpus' or k.startswith('fractalpus.'):\n"
        "        sys.modules.pop(k, None)\n"
        f"jts_path = {str(plugin_dir / 'scripts' / 'jev_tile_search.py')!r}\n"
        "jts_spec = importlib.util.spec_from_file_location('scripts.jev_tile_search', jts_path)\n"
        "jts_mod = importlib.util.module_from_spec(jts_spec)\n"
        "sys.modules['scripts.jev_tile_search'] = jts_mod\n"
        "jts_spec.loader.exec_module(jts_mod)\n"
        f"hook_path = {str(plugin_dir / 'hooks' / 'tool_output_spooled_filter.py')!r}\n"
        "h_spec = importlib.util.spec_from_file_location('hooks.tool_output_spooled_filter', hook_path)\n"
        "h_mod = importlib.util.module_from_spec(h_spec)\n"
        "sys.modules['hooks.tool_output_spooled_filter'] = h_mod\n"
        "h_spec.loader.exec_module(h_mod)\n"
        "payload = ('log line ok\\n' * 1600)\n"
        "res = h_mod.filter_tool_output(\n"
        "    payload,\n"
        "    threshold_bytes=16384,\n"
        f"    spool_dir={str(work_dir / 'spools')!r},\n"
        f"    ledger_path={str(work_dir / 'ledger.jsonl')!r},\n"
        "    live=False,\n"
        "    log_ledger=False,\n"
        ")\n"
        "print(json.dumps({\n"
        "    'jts_loaded': h_mod.jev_tile_search is not None,\n"
        "    'spooled': res.get('spooled'),\n"
        "    'source': res.get('source'),\n"
        "    'failure_reasons': res.get('failure_reasons', []),\n"
        "    'usd_cost_zero_tokens': jts_mod.estimate_usd_cost(0),\n"
        "    'usd_cost_1000_tokens': jts_mod.estimate_usd_cost(1000),\n"
        "}))\n"
    )
    env = _clean_env(tmp_path)
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [sys.executable, "-B", "-S", "-c", probe],
        capture_output=True,
        cwd=str(work_dir),
        env=env,
        timeout=15.0,
    )
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    stdout_text = proc.stdout.decode("utf-8", errors="replace")
    _assert_no_traceback(stderr_text, "standalone_plugin_layout")
    assert proc.returncode == 0, f"standalone plugin probe failed: rc={proc.returncode}; stderr={stderr_text}"
    parsed = _assert_clean_stdout_json_or_empty(stdout_text, "standalone_plugin_layout")
    assert isinstance(parsed, dict)
    assert parsed["jts_loaded"] is True, f"jev_tile_search failed to load in standalone layout: {parsed}"
    assert parsed["spooled"] is True, f"Expected >16KB payload to spool: {parsed}"
    assert "jev_tile_search_unavailable" not in parsed["failure_reasons"], (
        f"Unexpected jev_tile_search_unavailable in standalone layout: {parsed}"
    )
    assert isinstance(parsed["usd_cost_1000_tokens"], float)


def test_load_script_module_preserves_diagnostic_on_missing_script(monkeypatch: pytest.MonkeyPatch) -> None:
    """When _load_script_module genuinely fails, it records a diagnostic error and
    classify_keep_filter surfaces it alongside jev_tile_search_unavailable.
    """
    mod = _load_module(HOOKS_DIR / "tool_output_spooled_filter.py", "_test_tool_output_spooled_filter_diag")
    missing_name = "_definitely_missing_script_w10_6"
    mod._SCRIPT_LOAD_ERRORS.pop(missing_name, None)
    assert mod._load_script_module(missing_name, required=False) is None
    assert missing_name in mod._SCRIPT_LOAD_ERRORS
    assert mod._SCRIPT_LOAD_ERRORS[missing_name]

    sentinel_err = "file:FileNotFoundError:simulated missing ledger.py"
    monkeypatch.setattr(mod, "jev_tile_search", None)
    monkeypatch.setitem(mod._SCRIPT_LOAD_ERRORS, "jev_tile_search", sentinel_err)
    res = mod.classify_keep_filter("some output", spool_path="spool.txt", receipts={})
    assert "jev_tile_search_unavailable" in res["failure_reasons"]
    assert sentinel_err in res["failure_reasons"]
