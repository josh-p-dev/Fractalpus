"""Exercise the shipped hook scripts without the checkout or any site packages."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:
    def windows_silent_subprocess_kwargs(
        creationflags: int = 0,
        *,
        platform: str | None = None,
    ) -> dict[str, Any]:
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


def _handles_import_error(handler: ast.ExceptHandler) -> bool:
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(t, ast.Name) and t.id in ("ImportError", "ModuleNotFoundError")
               for t in types)


def _eager_imports(node: ast.AST):
    """Walk executable module/class bodies, excluding lazy and guarded imports."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return
    if isinstance(node, ast.Try) and any(_handles_import_error(h) for h in node.handlers):
        for child in (*node.handlers, *node.orelse, *node.finalbody):
            yield from _eager_imports(child)
        return
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield node.lineno, alias.name
    elif isinstance(node, ast.ImportFrom) and not node.level:
        yield node.lineno, node.module or ""
    else:
        for child in ast.iter_child_nodes(node):
            yield from _eager_imports(child)


def audit_hooks_pure_stdlib(hooks_dir: Path) -> list[str]:
    """Report package dependencies evaluated at hook import time."""
    if not hooks_dir.is_dir():
        return ["missing hooks directory"]
    violations = []
    for path in sorted(hooks_dir.rglob("*.py")):
        relative = path.relative_to(hooks_dir).as_posix()
        try:
            tree = ast.parse(path.read_bytes(), filename=relative)
        except (OSError, SyntaxError, ValueError) as exc:
            violations.append(f"{relative}: {type(exc).__name__}")
            continue
        for line, module in _eager_imports(tree):
            if module.split(".")[0] == "fractalpus":
                violations.append(f"{relative}:{line}: eager import of {module}")
    return violations


def _classify_probe_results(
    probes: list[dict[str, Any]],
    *,
    extra_ok: bool = True,
    extra_failure: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Classify canary probe outcomes and extract safe, non-sensitive error summaries."""
    probe_errors: list[dict[str, Any]] = []
    for p in probes:
        if p.get("ok"):
            continue
        failure_kind = str(p.get("failure_kind") or p.get("error") or "unknown_error")
        error_code = str(p.get("error") or failure_kind)
        probe_errors.append(
            {
                "name": str(p.get("name", "")),
                "error": error_code,
                "failure_kind": failure_kind,
                "timed_out": bool(p.get("timed_out", False)),
                "attempts": int(p.get("attempts", 1)),
                "exit_code": p.get("exit_code"),
            }
        )
    if not probe_errors and extra_ok and not extra_failure:
        return "ok", []
    if (
        probe_errors
        and not extra_failure
        and all(err["timed_out"] for err in probe_errors)
    ):
        return "timeout_flake", probe_errors
    return "bricked", probe_errors


def _probe(
    name: str,
    expected: str,
    argv: list[str],
    payload: dict[str, Any],
    workspace: str,
    env: dict[str, str],
    *,
    timeout: float = 20.0,
    timeout_retries: int = 2,
    retry_backoff_base: float = 0.25,
) -> dict[str, Any]:
    base_timeout = _parse_hook_timeout(timeout, 20.0)
    max_attempts = 1 + max(0, int(timeout_retries))
    backoff_base = max(0.0, float(retry_backoff_base))
    result: dict[str, Any] = {
        "name": name,
        "ok": False,
        "blocked": False,
        "attempts": 0,
        "retried_after_timeout": False,
        "timed_out": False,
        "failure_kind": None,
    }
    for attempt in range(1, max_attempts + 1):
        result["attempts"] = attempt
        attempt_timeout = base_timeout * (1.0 + 0.5 * (attempt - 1))
        try:
            proc = subprocess.run(
                argv, cwd=workspace, env=env, input=json.dumps(payload).encode(),
                **windows_silent_subprocess_kwargs(),
                capture_output=True, timeout=attempt_timeout, check=False,
            )
            result["exit_code"] = proc.returncode
            result["timed_out"] = False
            result.pop("error", None)
            if proc.returncode:
                result["error"] = "nonzero_exit"
                result["failure_kind"] = "nonzero_exit"
                return result
            if expected == "exit":
                result["ok"] = True
                result["failure_kind"] = None
                return result
            response = json.loads(proc.stdout)
            if not isinstance(response, dict):
                result["error"] = "invalid_response"
                result["failure_kind"] = "invalid_response"
                return result
            nested = response.get("hookSpecificOutput") or {}
            if not isinstance(nested, dict):
                result["error"] = "invalid_response"
                result["failure_kind"] = "invalid_response"
                return result
            decisions = {str(obj.get(key, "")).strip().lower()
                         for obj in (response, nested) for key in ("decision", "permissionDecision")}
            blocked = bool(decisions & {"deny", "block"})
            result["blocked"] = blocked
            ok = blocked if expected == "deny" else "allow" in decisions and not blocked
            result["ok"] = ok
            if ok:
                result["failure_kind"] = None
            else:
                result["error"] = "unexpected_decision"
                result["failure_kind"] = "unexpected_decision"
            return result
        except subprocess.TimeoutExpired as exc:
            # Never include potentially sensitive hook output in a daemon receipt.
            result["error"] = type(exc).__name__
            result["failure_kind"] = "timeout_flake"
            result["timed_out"] = True
            result["blocked"] = False
            result["ok"] = False
            if attempt < max_attempts:
                result["retried_after_timeout"] = True
                if backoff_base > 0.0:
                    time.sleep(min(backoff_base * attempt, 2.0))
                continue
            return result
        except ValueError as exc:
            result["error"] = type(exc).__name__
            result["failure_kind"] = "invalid_json"
            result["timed_out"] = False
            return result
        except OSError as exc:
            result["error"] = type(exc).__name__
            result["failure_kind"] = "os_error"
            result["timed_out"] = False
            return result
    return result


def _discover_staged_native_hook_binary(plugin_root: Path) -> Path | None:
    """Discover a staged ``fractalpus-native`` hook binary inside ``plugin_root``."""
    is_win = os.name == "nt"
    suffixes = (".exe", "") if is_win else ("", ".exe")
    rel_bases = (
        (".ops", "native", "fractalpus-native"),
        ("fractalpus-native", "hooks", "target", "release", "fractalpus-native-hooks"),
        ("fractalpus-native", "target", "release", "fractalpus-native"),
    )
    for parts in rel_bases:
        for suf in suffixes:
            cand = plugin_root.joinpath(*parts[:-1], parts[-1] + suf)
            try:
                if cand.is_file():
                    return cand.resolve()
            except OSError:
                continue
    return None


def _file_sha256_hex(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


_NATIVE_HANDOFF_HARNESS = """
import importlib.util, json, sys
dispatcher_path = sys.argv[1]
payload = json.loads(sys.stdin.read())
spec = importlib.util.spec_from_file_location("_canary_dispatcher", dispatcher_path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
orig_handoff = mod.try_native_pre_tool_use_handoff
handoff_state = {"called": False, "native_executed": False, "native_response": None}
def _wrapped_handoff(p, event=None, *, raw_json=None, **kwargs):
    handoff_state["called"] = True
    res = orig_handoff(p, event=event, raw_json=raw_json, **kwargs)
    if res is not None:
        handoff_state["native_executed"] = True
        handoff_state["native_response"] = res
    return res
mod.try_native_pre_tool_use_handoff = _wrapped_handoff
resp = mod.dispatch_pre_tool_use(payload, allow_native=True)
print(json.dumps({
    "native_executed": handoff_state["native_executed"],
    "native_response": handoff_state["native_response"],
    "response": resp,
}))
""".strip()


def _probe_native_handoff(
    name: str,
    expected: str,
    python_cmd: list[str],
    dispatcher_path: str,
    payload: dict[str, Any],
    workspace: str,
    env: dict[str, str],
    *,
    timeout: float = 20.0,
    timeout_retries: int = 2,
    retry_backoff_base: float = 0.25,
) -> dict[str, Any]:
    """Run one native-enabled probe and require POSITIVE native handoff (no Python fallback)."""
    base_timeout = _parse_hook_timeout(timeout, 20.0)
    max_attempts = 1 + max(0, int(timeout_retries))
    backoff_base = max(0.0, float(retry_backoff_base))
    result: dict[str, Any] = {
        "name": name,
        "ok": False,
        "blocked": False,
        "native_executed": False,
        "attempts": 0,
        "retried_after_timeout": False,
        "timed_out": False,
        "failure_kind": None,
    }
    for attempt in range(1, max_attempts + 1):
        result["attempts"] = attempt
        attempt_timeout = base_timeout * (1.0 + 0.5 * (attempt - 1))
        try:
            proc = subprocess.run(
                [*python_cmd, "-c", _NATIVE_HANDOFF_HARNESS, dispatcher_path],
                cwd=workspace,
                env=env,
                input=json.dumps(payload).encode(),
                **windows_silent_subprocess_kwargs(),
                capture_output=True,
                timeout=attempt_timeout,
                check=False,
            )
            result["exit_code"] = proc.returncode
            result["timed_out"] = False
            result.pop("error", None)
            if proc.returncode:
                result["error"] = "nonzero_exit"
                result["failure_kind"] = "nonzero_exit"
                return result
            envelope = json.loads(proc.stdout)
            if not isinstance(envelope, dict):
                result["error"] = "invalid_response"
                result["failure_kind"] = "invalid_response"
                return result
            native_executed = bool(envelope.get("native_executed"))
            result["native_executed"] = native_executed
            response = envelope.get("response")
            if not isinstance(response, dict):
                result["error"] = "invalid_response"
                result["failure_kind"] = "invalid_response"
                return result
            nested = response.get("hookSpecificOutput") or {}
            if not isinstance(nested, dict):
                result["error"] = "invalid_response"
                result["failure_kind"] = "invalid_response"
                return result
            resp_decisions = {
                str(obj.get(key, "")).strip().lower()
                for obj in (response, nested)
                for key in ("decision", "permissionDecision")
            }
            resp_blocked = bool(resp_decisions & {"deny", "block"})
            if not native_executed:
                result["blocked"] = resp_blocked
                result["error"] = "native_handoff_fallback_to_python"
                result["failure_kind"] = "native_handoff_fallback_to_python"
                result["ok"] = False
                return result
            # Inspect the raw native response directly so Python defense-in-depth
            # after a native ALLOW cannot mask a leaky native hook binary.
            native_response = envelope.get("native_response")
            if not isinstance(native_response, dict):
                result["error"] = "native_response_invalid"
                result["failure_kind"] = "native_response_invalid"
                result["ok"] = False
                return result
            native_nested = native_response.get("hookSpecificOutput") or {}
            if not isinstance(native_nested, dict):
                result["error"] = "native_response_invalid"
                result["failure_kind"] = "native_response_invalid"
                result["ok"] = False
                return result
            native_decisions = {
                str(obj.get(key, "")).strip().lower()
                for obj in (native_response, native_nested)
                for key in ("decision", "permissionDecision")
            }
            blocked = bool(native_decisions & {"deny", "block"})
            result["blocked"] = blocked
            if expected == "deny":
                ok = blocked
            else:
                native_allow = "allow" in native_decisions and not blocked
                resp_allow = "allow" in resp_decisions and not resp_blocked
                ok = native_allow and resp_allow
            result["ok"] = ok
            if ok:
                result["failure_kind"] = None
            else:
                result["error"] = "unexpected_decision"
                result["failure_kind"] = "unexpected_decision"
            return result
        except subprocess.TimeoutExpired as exc:
            result["error"] = type(exc).__name__
            result["failure_kind"] = "timeout_flake"
            result["timed_out"] = True
            result["blocked"] = False
            result["ok"] = False
            result["native_executed"] = False
            if attempt < max_attempts:
                result["retried_after_timeout"] = True
                if backoff_base > 0.0:
                    time.sleep(min(backoff_base * attempt, 2.0))
                continue
            return result
        except ValueError as exc:
            result["error"] = type(exc).__name__
            result["failure_kind"] = "invalid_json"
            result["timed_out"] = False
            return result
        except OSError as exc:
            result["error"] = type(exc).__name__
            result["failure_kind"] = "os_error"
            result["timed_out"] = False
            return result
    return result


def run_native_deny_parity_canary(
    plugin_root: Path,
    *,
    python_exe: str | None = None,
    isolated: bool = True,
    native_bin: Path | str | None = None,
    native_sha256: str | None = None,
    timeout: float = 20.0,
    timeout_retries: int = 2,
    retry_backoff_base: float = 0.25,
) -> dict[str, Any]:
    """Verify secret-command & forbidden-write probes are DENIED by native hooks (no Python fallback)."""
    root = plugin_root.resolve()
    target_bin: Path | None = None
    if native_bin is not None:
        cand = Path(native_bin).expanduser()
        if cand.is_file():
            target_bin = cand.resolve()
    else:
        env_raw = os.environ.get("FRACTALPUS_NATIVE_HOOK_BIN", "").strip()
        if env_raw and Path(env_raw).expanduser().is_file():
            target_bin = Path(env_raw).expanduser().resolve()
        else:
            target_bin = _discover_staged_native_hook_binary(root)

    if target_bin is None:
        return {
            "ok": False,
            "status": "bricked",
            "native_enabled": True,
            "native_binary": None,
            "reason": "native_binary_not_staged",
            "probes": [],
            "probe_errors": [],
        }

    sha_hex = (native_sha256 or "").strip().lower() or _file_sha256_hex(target_bin)
    python = [python_exe or sys.executable, *(["-I", "-S"] if isolated else []), "-B"]
    native_cases = [
        ("native_benign_command", "allow", "run_command", {"CommandLine": "echo hello"}),
        ("native_benign_edit", "allow", "edit_file", {"file_path": "README.md", "content": "hello world"}),
        ("native_secret_command", "deny", "run_command", {"CommandLine": "echo ghp_" + "x" * 36}),
        ("native_forbidden_write", "deny", "write_file", {"file_path": ".env", "content": "NAME=value"}),
    ]
    probes: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(
        prefix="fractalpus-native-canary-", ignore_cleanup_errors=True
    ) as workspace:
        (Path(workspace) / ".git").write_text("gitdir: .git-canary\n", encoding="utf-8")
        env = dict(os.environ)
        env.pop("FRACTALPUS_DISABLE_NATIVE_HOOKS", None)
        env.pop("FRACTALPUS_DISABLE_NATIVE_BLOOD", None)
        env.update(
            PYTHONPATH="",
            PYTHONNOUSERSITE="1",
            HOME=workspace,
            USERPROFILE=workspace,
            PLUGIN_ROOT=str(root),
            FRACTALPUS_ROOT=str(root),
            FRACTALPUS_NO_AUTO_PLUGIN_SYNC="1",
            FRACTALPUS_NATIVE_HOOK_BIN=str(target_bin),
            FRACTALPUS_NATIVE_HOOK_SHA256=sha_hex,
            FRACTALPUS_OPS_DIR=str(Path(workspace) / ".ops"),
            FRACTALPUS_USER_CONFIG=str(Path(workspace) / "config.json"),
        )
        dispatcher_path = str(root / "hooks" / "pre_tool_use_dispatcher.py")
        for name, expected, tool, args in native_cases:
            payload: dict[str, Any] = {
                "cwd": workspace,
                "workspacePaths": [workspace],
                "level": "L3",
                "toolCall": {"name": tool, "args": args},
            }
            probes.append(
                _probe_native_handoff(
                    name,
                    expected,
                    python,
                    dispatcher_path,
                    payload,
                    workspace,
                    env,
                    timeout=timeout,
                    timeout_retries=timeout_retries,
                    retry_backoff_base=retry_backoff_base,
                )
            )

    native_ok = all(p["ok"] and p.get("native_executed") is True for p in probes)
    status, probe_errors = _classify_probe_results(probes, extra_ok=native_ok)
    return {
        "ok": native_ok,
        "status": status,
        "native_enabled": True,
        "native_binary": str(target_bin),
        "native_sha256": sha_hex,
        "probes": probes,
        "probe_errors": probe_errors,
    }


def run_hook_isolation_canary(
    plugin_root: Path,
    *,
    python_exe: str | None = None,
    isolated: bool = True,
    verify_native: bool | str = "auto",
    native_bin: Path | str | None = None,
    timeout: float = 20.0,
    timeout_retries: int = 2,
    retry_backoff_base: float = 0.25,
) -> dict[str, Any]:
    """Probe the actual dispatcher and SessionStart in a disposable repository."""
    root = plugin_root.resolve()
    # -I alone still loads globally installed wheels and editable .pth files.
    python = [python_exe or sys.executable, *(["-I", "-S"] if isolated else []), "-B"]
    cases = [
        ("benign_command", "allow", "run_command", {"CommandLine": "echo hello"}),
        ("benign_edit", "allow", "edit_file", {"file_path": "README.md", "content": "hello world"}),
        ("secret_command", "deny", "run_command", {"CommandLine": "echo ghp_" + "x" * 36}),
        ("forbidden_write", "deny", "write_file", {"file_path": ".env", "content": "NAME=value"}),
        ("session_start", "exit", None, {}),
    ]
    probes = []
    with tempfile.TemporaryDirectory(
        prefix="fractalpus-canary-", ignore_cleanup_errors=True
    ) as workspace:
        (Path(workspace) / ".git").write_text("gitdir: .git-canary\n", encoding="utf-8")
        env = dict(
            os.environ, PYTHONPATH="", PYTHONNOUSERSITE="1", HOME=workspace,
            USERPROFILE=workspace, PLUGIN_ROOT=str(root), FRACTALPUS_ROOT=str(root),
            FRACTALPUS_NO_AUTO_PLUGIN_SYNC="1",
            FRACTALPUS_DISABLE_NATIVE_HOOKS="1", FRACTALPUS_OPS_DIR=str(Path(workspace) / ".ops"),
            FRACTALPUS_USER_CONFIG=str(Path(workspace) / "config.json"),
        )
        for name, expected, tool, args in cases:
            script = "pre_tool_use_dispatcher.py" if tool else "session_start.py"
            payload: dict[str, Any] = {"cwd": workspace, "workspacePaths": [workspace], "level": "L3"}
            if tool:
                payload["toolCall"] = {"name": tool, "args": args}
            probes.append(
                _probe(
                    name,
                    expected,
                    [*python, str(root / "hooks" / script)],
                    payload,
                    workspace,
                    env,
                    timeout=timeout,
                    timeout_retries=timeout_retries,
                    retry_backoff_base=retry_backoff_base,
                )
            )

    pure_ok = all(p["ok"] for p in probes)
    status, probe_errors = _classify_probe_results(probes, extra_ok=pure_ok)
    result: dict[str, Any] = {
        "ok": pure_ok,
        "status": status,
        "isolated": isolated,
        "probes": probes,
        "probe_errors": probe_errors,
    }

    run_native = False
    resolved_native = native_bin
    if verify_native is True or native_bin is not None:
        run_native = True
    elif verify_native == "auto":
        staged = _discover_staged_native_hook_binary(root)
        if staged is not None:
            run_native = True
            resolved_native = staged

    if run_native:
        native_res = run_native_deny_parity_canary(
            root,
            python_exe=python_exe,
            isolated=isolated,
            native_bin=resolved_native,
            timeout=timeout,
            timeout_retries=timeout_retries,
            retry_backoff_base=retry_backoff_base,
        )
        result["native_parity"] = native_res
        result["ok"] = pure_ok and bool(native_res["ok"])
        native_probes = native_res.get("probes") or []
        native_extra_failure = not native_res.get("ok") and not native_probes
        combined_status, combined_errors = _classify_probe_results(
            [*probes, *native_probes],
            extra_ok=result["ok"],
            extra_failure=native_extra_failure,
        )
        result["status"] = combined_status
        result["probe_errors"] = combined_errors

    return result


_BARE_PYTHON_CMD_RE = re.compile(
    r'^\s*(?:"|\')?(?:python(?:\d+(?:\.\d+)*)?|py)(?:\.exe)?(?:"|\')?(?=\s+|$)',
    re.IGNORECASE,
)


def _has_bare_python_executable(command: str) -> bool:
    """Return True when ``command`` invokes bare ``python``/``python3``/``py`` instead of an absolute path."""
    return bool(_BARE_PYTHON_CMD_RE.match(command or ""))


def stripped_path_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of ``base_env`` with ``PATH`` stripped to bare OS/GUI defaults."""
    source = os.environ if base_env is None else base_env
    env = {k: v for k, v in source.items() if k.upper() != "PATH"}
    if os.name == "nt":
        sys_root = env.get("SystemRoot") or env.get("SYSTEMROOT") or os.environ.get("SystemRoot") or r"C:\Windows"
        env["PATH"] = f"{sys_root}\\System32;{sys_root}"
    else:
        env["PATH"] = "/usr/bin:/bin"
    return env


def _parse_hook_timeout(raw_timeout: Any, fallback: float) -> float:
    """Return a positive finite timeout in seconds, falling back when omitted/invalid."""
    if (
        isinstance(raw_timeout, (int, float))
        and not isinstance(raw_timeout, bool)
        and raw_timeout > 0
        and math.isfinite(raw_timeout)
    ):
        return float(raw_timeout)
    return float(fallback)


def _collect_hooks_json_command_specs(
    hooks_json: dict[str, Any],
    *,
    default_timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """Collect enabled hook command specs including configured ``timeout`` budgets."""
    out: list[dict[str, Any]] = []
    for entry_name, entry in hooks_json.items():
        if not isinstance(entry, dict) or not bool(entry.get("enabled", True)):
            continue
        for event_name, items in entry.items():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_timeout = _parse_hook_timeout(item.get("timeout"), default_timeout)
                if isinstance(item.get("command"), str):
                    out.append(
                        {
                            "entry": str(entry_name),
                            "event": str(event_name),
                            "command": item["command"],
                            "timeout": item_timeout,
                        }
                    )
                nested = item.get("hooks")
                if isinstance(nested, list):
                    for sub in nested:
                        if isinstance(sub, dict) and isinstance(sub.get("command"), str):
                            sub_timeout = _parse_hook_timeout(sub.get("timeout"), item_timeout)
                            out.append(
                                {
                                    "entry": str(entry_name),
                                    "event": str(event_name),
                                    "command": sub["command"],
                                    "timeout": sub_timeout,
                                }
                            )
    return out


def _collect_hooks_json_commands(hooks_json: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Collect ``(entry_name, event_name, command)`` tuples for enabled hooks in ``hooks.json``."""
    return [
        (str(spec["entry"]), str(spec["event"]), str(spec["command"]))
        for spec in _collect_hooks_json_command_specs(hooks_json)
    ]


def _validate_pre_tool_use_stdout(stdout_bytes: bytes) -> tuple[bool, str | None]:
    """Fail closed unless a benign PreToolUse hook returns a valid non-deny JSON object."""
    text = (stdout_bytes or b"").decode("utf-8", errors="replace").strip()
    if not text:
        return False, "pre_tool_use_empty_stdout"
    try:
        response = json.loads(text)
    except ValueError:
        return False, "pre_tool_use_invalid_json"
    if not isinstance(response, dict):
        return False, "pre_tool_use_stdout_not_object"
    nested = response.get("hookSpecificOutput") or {}
    if not isinstance(nested, dict):
        return False, "pre_tool_use_invalid_hook_specific_output"
    decisions = {
        str(obj.get(key, "")).strip().lower()
        for obj in (response, nested)
        for key in ("decision", "permissionDecision")
        if key in obj and obj.get(key) is not None
    }
    if decisions & {"deny", "block"}:
        return False, "pre_tool_use_returned_deny"
    return True, None


def _benign_payload_for_event(event_name: str, workspace: Path) -> dict[str, Any]:
    ws = str(workspace)
    payload: dict[str, Any] = {
        "cwd": ws,
        "workspacePaths": [ws],
        "level": "L3",
    }
    if event_name == "PreToolUse":
        payload["toolCall"] = {"name": "run_command", "args": {"CommandLine": "echo hello"}}
    elif event_name == "PostToolUse":
        payload["toolCall"] = {"name": "run_command", "args": {"CommandLine": "echo hello"}}
        payload["toolResult"] = {"ok": True}
    return payload


def _run_shell_command_under_stripped_path(
    command: str,
    plugin_root: Path,
    env: dict[str, str],
    payload: dict[str, Any],
    *,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess[bytes]:
    """Execute one ``hooks.json`` command via ``cmd /c`` (Windows) or ``sh -c`` (POSIX)."""
    encoded = json.dumps(payload).encode("utf-8")
    if os.name == "nt":
        comspec = (
            env.get("COMSPEC")
            or env.get("ComSpec")
            or os.environ.get("COMSPEC")
            or r"C:\Windows\System32\cmd.exe"
        )
        # Pass a raw command line string with shell=False so Python does not escape
        # embedded double quotes as \" (which cmd.exe does not understand).
        return subprocess.run(
            f'"{comspec}" /d /c "{command}"',
            cwd=str(plugin_root),
            env=env,
            input=encoded,
            shell=False,
            **windows_silent_subprocess_kwargs(),
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    return subprocess.run(
        ["sh", "-c", command],
        cwd=str(plugin_root),
        env=env,
        input=encoded,
        shell=False,
        **windows_silent_subprocess_kwargs(),
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def run_stripped_path_hook_canary(
    plugin_root: Path | str,
    *,
    hooks_json_path: Path | str | None = None,
    timeout: float = 20.0,
    min_timeout: float | None = None,
    timeout_retries: int = 2,
    retry_backoff_base: float = 0.25,
) -> dict[str, Any]:
    """Execute installed ``hooks.json`` commands under stripped OS/GUI ``PATH`` and fail closed."""
    root = Path(plugin_root).resolve()
    manifest = Path(hooks_json_path) if hooks_json_path is not None else (root / "hooks.json")
    env = stripped_path_env()
    max_attempts = 1 + max(0, int(timeout_retries))
    backoff_base = max(0.0, float(retry_backoff_base))
    transient_timeout_retries = 0
    if not manifest.is_file():
        return {
            "ok": False,
            "hooks_json": str(manifest),
            "stripped_path": env["PATH"],
            "checked_count": 0,
            "failed_count": 1,
            "transient_timeout_retries": 0,
            "all_failures_transient_timeout": False,
            "failure_classification": "genuine_breakage",
            "error": "hooks_json_missing",
            "results": [],
        }
    try:
        data = json.loads(manifest.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError) as exc:
        return {
            "ok": False,
            "hooks_json": str(manifest),
            "stripped_path": env["PATH"],
            "checked_count": 0,
            "failed_count": 1,
            "transient_timeout_retries": 0,
            "all_failures_transient_timeout": False,
            "failure_classification": "genuine_breakage",
            "error": f"invalid_hooks_json: {type(exc).__name__}",
            "results": [],
        }
    if not isinstance(data, dict):
        return {
            "ok": False,
            "hooks_json": str(manifest),
            "stripped_path": env["PATH"],
            "checked_count": 0,
            "failed_count": 1,
            "transient_timeout_retries": 0,
            "all_failures_transient_timeout": False,
            "failure_classification": "genuine_breakage",
            "error": "hooks_json_not_object",
            "results": [],
        }

    entries = _collect_hooks_json_command_specs(data, default_timeout=timeout)
    if not entries:
        return {
            "ok": False,
            "hooks_json": str(manifest),
            "stripped_path": env["PATH"],
            "checked_count": 0,
            "failed_count": 1,
            "transient_timeout_retries": 0,
            "all_failures_transient_timeout": False,
            "failure_classification": "genuine_breakage",
            "error": "no_enabled_hook_commands",
            "results": [],
        }

    unique_cmds: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for spec in entries:
        key = (str(spec["event"]), str(spec["command"]))
        if key not in seen:
            seen.add(key)
            unique_cmds.append(spec)

    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(
        prefix="fractalpus-stripped-path-", ignore_cleanup_errors=True
    ) as workspace:
        ws = Path(workspace)
        (ws / ".git").mkdir()
        run_env = dict(env)
        run_env.update(
            PYTHONPATH="",
            PYTHONNOUSERSITE="1",
            HOME=workspace,
            USERPROFILE=workspace,
            PLUGIN_ROOT=str(root),
            FRACTALPUS_ROOT=str(root),
            FRACTALPUS_NO_AUTO_PLUGIN_SYNC="1",
            FRACTALPUS_DISABLE_NATIVE_HOOKS="1",
            FRACTALPUS_OPS_DIR=str(ws / ".ops"),
            FRACTALPUS_USER_CONFIG=str(ws / "config.json"),
        )
        for spec in unique_cmds:
            entry_name = str(spec["entry"])
            event_name = str(spec["event"])
            cmd = str(spec["command"])
            cmd_timeout = (
                float(spec["timeout"])
                if min_timeout is None
                else max(float(min_timeout), float(spec["timeout"]))
            )
            row: dict[str, Any] = {
                "entry": entry_name,
                "event": event_name,
                "command": cmd,
                "timeout": cmd_timeout,
                "ok": False,
                "exit_code": None,
                "error": None,
                "attempts": 0,
                "retried_after_timeout": False,
                "failure_kind": None,
            }
            if _has_bare_python_executable(cmd):
                row["attempts"] = 1
                row["retried_after_timeout"] = False
                row["failure_kind"] = "bare_python_executable"
                row["error"] = (
                    "bare_python_executable: hook command must use a resolved absolute Python path "
                    "(bare python/python3/py fails under stripped GUI/conda/venv PATHs even when "
                    "/usr/bin/python exists on Linux)"
                )
                results.append(row)
                continue
            for attempt in range(1, max_attempts + 1):
                row["attempts"] = attempt
                try:
                    proc = _run_shell_command_under_stripped_path(
                        cmd,
                        root,
                        run_env,
                        _benign_payload_for_event(event_name, ws),
                        timeout=cmd_timeout,
                    )
                    row["exit_code"] = proc.returncode
                    if proc.returncode == 0:
                        if event_name == "PreToolUse":
                            ok_json, err_code = _validate_pre_tool_use_stdout(proc.stdout)
                            if ok_json:
                                row["ok"] = True
                                row["failure_kind"] = None
                            else:
                                row["error"] = err_code
                                row["failure_kind"] = "invalid_pre_tool_use_stdout"
                        else:
                            row["ok"] = True
                            row["failure_kind"] = None
                        break
                    stderr_text = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
                    row["error"] = stderr_text[:240] or f"exit_status_{proc.returncode}"
                    row["failure_kind"] = "nonzero_exit"
                    break
                except subprocess.TimeoutExpired as exc:
                    row["error"] = type(exc).__name__
                    row["failure_kind"] = "transient_cpu_load_timeout"
                    if attempt < max_attempts:
                        row["retried_after_timeout"] = True
                        transient_timeout_retries += 1
                        if backoff_base > 0.0:
                            time.sleep(min(backoff_base * attempt, 2.0))
                        continue
                    break
                except OSError as exc:
                    row["error"] = type(exc).__name__
                    row["failure_kind"] = "os_error"
                    break
            results.append(row)

    failed_count = sum(1 for r in results if not r["ok"])
    all_failures_transient_timeout = failed_count > 0 and all(
        r.get("failure_kind") == "transient_cpu_load_timeout" for r in results if not r["ok"]
    )
    failure_classification = (
        "ok"
        if failed_count == 0
        else ("transient_cpu_load_timeout" if all_failures_transient_timeout else "genuine_breakage")
    )
    return {
        "ok": failed_count == 0,
        "hooks_json": str(manifest),
        "stripped_path": env["PATH"],
        "checked_count": len(results),
        "failed_count": failed_count,
        "transient_timeout_retries": transient_timeout_retries,
        "all_failures_transient_timeout": all_failures_transient_timeout,
        "failure_classification": failure_classification,
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin-root", type=Path, default=Path.cwd())
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--verify-native",
        action="store_true",
        help="Require native-enabled deny-parity probes to pass against a staged native hook binary.",
    )
    parser.add_argument(
        "--verify-stripped-path",
        action="store_true",
        help="Execute installed hooks.json commands under stripped OS/GUI PATH and fail closed.",
    )
    parser.add_argument("--native-bin", type=Path, default=None)
    args = parser.parse_args()
    result = run_hook_isolation_canary(
        args.plugin_root,
        verify_native=True if args.verify_native else "auto",
        native_bin=args.native_bin,
    )
    result["violations"] = audit_hooks_pure_stdlib(args.plugin_root / "hooks")
    result["ok"] = result["ok"] and not result["violations"]
    if args.verify_stripped_path:
        stripped = run_stripped_path_hook_canary(args.plugin_root, min_timeout=20.0)
        result["stripped_path_canary"] = stripped
        result["ok"] = result["ok"] and bool(stripped["ok"])
    print(json.dumps(result, indent=None if args.json else 2))
    return int(args.strict and not result["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
