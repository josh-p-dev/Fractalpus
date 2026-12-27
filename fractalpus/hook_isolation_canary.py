"""Exercise the shipped hook scripts without the checkout or any site packages."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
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


def _probe(name: str, expected: str, argv: list[str], payload: dict[str, Any],
           workspace: str, env: dict[str, str]) -> dict[str, Any]:
    result = {"name": name, "ok": False, "blocked": False}
    try:
        proc = subprocess.run(
            argv, cwd=workspace, env=env, input=json.dumps(payload).encode(),
            **windows_silent_subprocess_kwargs(),
            capture_output=True, timeout=20, check=False,
        )
        result["exit_code"] = proc.returncode
        if proc.returncode:
            return result
        if expected == "exit":
            result["ok"] = True
            return result
        response = json.loads(proc.stdout)
        if not isinstance(response, dict):
            return result
        nested = response.get("hookSpecificOutput") or {}
        if not isinstance(nested, dict):
            return result
        decisions = {str(obj.get(key, "")).strip().lower()
                     for obj in (response, nested) for key in ("decision", "permissionDecision")}
        blocked = bool(decisions & {"deny", "block"})
        result["blocked"] = blocked
        result["ok"] = blocked if expected == "deny" else "allow" in decisions and not blocked
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        # Never include potentially sensitive hook output in a daemon receipt.
        result["error"] = type(exc).__name__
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
) -> dict[str, Any]:
    """Run one native-enabled probe and require POSITIVE native handoff (no Python fallback)."""
    result: dict[str, Any] = {
        "name": name,
        "ok": False,
        "blocked": False,
        "native_executed": False,
    }
    try:
        proc = subprocess.run(
            [*python_cmd, "-c", _NATIVE_HANDOFF_HARNESS, dispatcher_path],
            cwd=workspace,
            env=env,
            input=json.dumps(payload).encode(),
            **windows_silent_subprocess_kwargs(),
            capture_output=True,
            timeout=20,
            check=False,
        )
        result["exit_code"] = proc.returncode
        if proc.returncode:
            return result
        envelope = json.loads(proc.stdout)
        if not isinstance(envelope, dict):
            return result
        native_executed = bool(envelope.get("native_executed"))
        result["native_executed"] = native_executed
        response = envelope.get("response")
        if not isinstance(response, dict):
            return result
        nested = response.get("hookSpecificOutput") or {}
        if not isinstance(nested, dict):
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
            result["ok"] = False
            return result
        # Inspect the raw native response directly so Python defense-in-depth
        # after a native ALLOW cannot mask a leaky native hook binary.
        native_response = envelope.get("native_response")
        if not isinstance(native_response, dict):
            result["error"] = "native_response_invalid"
            result["ok"] = False
            return result
        native_nested = native_response.get("hookSpecificOutput") or {}
        if not isinstance(native_nested, dict):
            result["error"] = "native_response_invalid"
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
            result["ok"] = blocked
        else:
            native_allow = "allow" in native_decisions and not blocked
            resp_allow = "allow" in resp_decisions and not resp_blocked
            result["ok"] = native_allow and resp_allow
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        result["error"] = type(exc).__name__
    return result


def run_native_deny_parity_canary(
    plugin_root: Path,
    *,
    python_exe: str | None = None,
    isolated: bool = True,
    native_bin: Path | str | None = None,
    native_sha256: str | None = None,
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
            "native_enabled": True,
            "native_binary": None,
            "reason": "native_binary_not_staged",
            "probes": [],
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
        (Path(workspace) / ".git").mkdir()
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
                _probe_native_handoff(name, expected, python, dispatcher_path, payload, workspace, env)
            )

    return {
        "ok": all(p["ok"] and p.get("native_executed") is True for p in probes),
        "native_enabled": True,
        "native_binary": str(target_bin),
        "native_sha256": sha_hex,
        "probes": probes,
    }


def run_hook_isolation_canary(
    plugin_root: Path,
    *,
    python_exe: str | None = None,
    isolated: bool = True,
    verify_native: bool | str = "auto",
    native_bin: Path | str | None = None,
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
        (Path(workspace) / ".git").mkdir()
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
            probes.append(_probe(name, expected, [*python, str(root / "hooks" / script)],
                                 payload, workspace, env))

    pure_ok = all(p["ok"] for p in probes)
    result: dict[str, Any] = {"ok": pure_ok, "isolated": isolated, "probes": probes}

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
        )
        result["native_parity"] = native_res
        result["ok"] = pure_ok and bool(native_res["ok"])

    return result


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
    parser.add_argument("--native-bin", type=Path, default=None)
    args = parser.parse_args()
    result = run_hook_isolation_canary(
        args.plugin_root,
        verify_native=True if args.verify_native else "auto",
        native_bin=args.native_bin,
    )
    result["violations"] = audit_hooks_pure_stdlib(args.plugin_root / "hooks")
    result["ok"] = result["ok"] and not result["violations"]
    print(json.dumps(result, indent=None if args.json else 2))
    return int(args.strict and not result["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
