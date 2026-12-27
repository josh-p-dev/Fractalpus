"""Exercise the shipped hook scripts without the checkout or any site packages."""
from __future__ import annotations

import argparse
import ast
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
            capture_output=True, timeout=5, check=False,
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


def run_hook_isolation_canary(
    plugin_root: Path, *, python_exe: str | None = None, isolated: bool = True,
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
    with tempfile.TemporaryDirectory(prefix="fractalpus-canary-") as workspace:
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
    return {"ok": all(p["ok"] for p in probes), "isolated": isolated, "probes": probes}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin-root", type=Path, default=Path.cwd())
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result = run_hook_isolation_canary(args.plugin_root)
    result["violations"] = audit_hooks_pure_stdlib(args.plugin_root / "hooks")
    result["ok"] = result["ok"] and not result["violations"]
    print(json.dumps(result, indent=None if args.json else 2))
    return int(args.strict and not result["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
