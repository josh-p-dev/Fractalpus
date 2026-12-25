"""Optimistic Git worktree merge train, AST drift validator, and adversarial risk gate.

Pure Python 3.10+ standard library, zero external dependencies, cross-OS.

CLI usage:
    python -B scripts/merge_train.py run --branches b1 b2 ... --base main
        [--test-cmd "<cmd>"] [--dry-run] [--json] [--risk-gate]
        [--astra-cmd "<cmd>"] [--risk-threshold N]
        [--worktree-root DIR] [--repo-root DIR]
        [--receipt-out PATH] [--timeout SECONDS]

Exit codes:
    0  Batch passed or --dry-run completed cleanly.
    1  Batch failed (merge conflict, AST drift, risk gate, test failure, or ref error).
    2  Invalid CLI arguments.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import importlib
import inspect
import itertools
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

import importlib.util as _importlib_util

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path` or adding non-stdlib imports."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = _importlib_util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


_load_sibling_module = _load_sibling_loader().load_sibling_module
_se_mod = _load_sibling_module("summary_emitter", base_dir=Path(__file__).resolve().parent)
_emit_summary = _se_mod.emit_summary


def _load_fractalpus_submodule(submodule: str) -> Any:
    """Lazily load a `fractalpus.<submodule>` module without violating stdlib-only top imports."""
    full_name = f"fractalpus.{submodule}"
    existing = sys.modules.get(full_name)
    if existing is not None:
        return existing
    repo_root = Path(__file__).resolve().parent.parent
    pkg_dir = repo_root / "fractalpus"
    if (pkg_dir / f"{submodule}.py").is_file():
        pkg_mod = sys.modules.get("fractalpus")
        pkg_dir_str = str(pkg_dir)
        if pkg_mod is None:
            init_path = pkg_dir / "__init__.py"
            if init_path.is_file():
                spec = _importlib_util.spec_from_file_location(
                    "fractalpus",
                    init_path,
                    submodule_search_locations=[pkg_dir_str],
                )
                if spec is not None and spec.loader is not None:
                    pkg_mod = _importlib_util.module_from_spec(spec)
                    sys.modules["fractalpus"] = pkg_mod
                    try:
                        spec.loader.exec_module(pkg_mod)
                    except Exception:
                        sys.modules.pop("fractalpus", None)
                        raise
        else:
            pkg_file = getattr(pkg_mod, "__file__", None)
            try:
                same_pkg = bool(pkg_file) and Path(pkg_file).resolve().parent == pkg_dir.resolve()
            except OSError:
                same_pkg = False
            if not same_pkg:
                pkg_path = getattr(pkg_mod, "__path__", None)
                if pkg_path is not None and pkg_dir_str not in pkg_path:
                    if isinstance(pkg_path, list):
                        pkg_path.insert(0, pkg_dir_str)
                    else:
                        pkg_mod.__path__ = [pkg_dir_str, *pkg_path]
        return _load_sibling_module(
            submodule,
            base_dir=pkg_dir,
            cache_name=full_name,
        )
    try:
        return importlib.import_module(full_name)
    except ImportError:
        return _load_sibling_module(
            submodule,
            base_dir=pkg_dir,
            cache_name=full_name,
        )


def _load_train_autopilot():
    try:
        return importlib.import_module("fractalpus.train_autopilot")
    except ImportError:
        return _load_fractalpus_submodule("train_autopilot")


_AUTONOMOUS_RSI_BRANCH_PREFIXES: tuple[str, ...] = ("rsi/", "autopr/", "auto-rsi/")


def _is_autonomous_rsi_pr(
    branches: Sequence[str] = (),
    labels: Sequence[str] = (),
) -> bool:
    for branch in branches:
        norm = str(branch).strip().lower()
        if any(norm.startswith(prefix) for prefix in _AUTONOMOUS_RSI_BRANCH_PREFIXES):
            return True
    for label in labels:
        if str(label).strip().lower() == "autonomous-rsi":
            return True
    return False


def _load_immutable_rails() -> Any:
    full_name = "fractalpus.rsi.immutable_rails"
    if full_name in sys.modules:
        existing = sys.modules[full_name]
        if existing is None:
            raise ModuleNotFoundError(f"No module named '{full_name}'")
        return existing

    pkg_dir = Path(__file__).resolve().parent.parent / "fractalpus"
    rsi_dir = pkg_dir / "rsi"
    if (rsi_dir / "immutable_rails.py").is_file():
        pkg_dir_str = str(pkg_dir)
        pkg_mod = sys.modules.get("fractalpus")
        if pkg_mod is None:
            init_path = pkg_dir / "__init__.py"
            if init_path.is_file():
                spec = _importlib_util.spec_from_file_location(
                    "fractalpus",
                    init_path,
                    submodule_search_locations=[pkg_dir_str],
                )
                if spec is not None and spec.loader is not None:
                    pkg_mod = _importlib_util.module_from_spec(spec)
                    sys.modules["fractalpus"] = pkg_mod
                    try:
                        spec.loader.exec_module(pkg_mod)
                    except Exception:
                        sys.modules.pop("fractalpus", None)
                        raise
        else:
            pkg_path = getattr(pkg_mod, "__path__", None)
            if pkg_path is not None and pkg_dir_str not in pkg_path:
                if isinstance(pkg_path, list):
                    pkg_path.insert(0, pkg_dir_str)
                else:
                    pkg_mod.__path__ = [pkg_dir_str, *pkg_path]

        rsi_dir_str = str(rsi_dir)
        rsi_mod = sys.modules.get("fractalpus.rsi")
        if rsi_mod is None:
            rsi_init_path = rsi_dir / "__init__.py"
            if rsi_init_path.is_file():
                rsi_spec = _importlib_util.spec_from_file_location(
                    "fractalpus.rsi",
                    rsi_init_path,
                    submodule_search_locations=[rsi_dir_str],
                )
                if rsi_spec is not None and rsi_spec.loader is not None:
                    rsi_mod = _importlib_util.module_from_spec(rsi_spec)
                    sys.modules["fractalpus.rsi"] = rsi_mod
                    try:
                        rsi_spec.loader.exec_module(rsi_mod)
                    except Exception:
                        sys.modules.pop("fractalpus.rsi", None)
                        raise
        else:
            rsi_path = getattr(rsi_mod, "__path__", None)
            if rsi_path is not None and rsi_dir_str not in rsi_path:
                if isinstance(rsi_path, list):
                    rsi_path.insert(0, rsi_dir_str)
                else:
                    rsi_mod.__path__ = [rsi_dir_str, *rsi_path]

        return importlib.import_module(full_name)

    return importlib.import_module(full_name)


def _check_pr_immutable_rails(
    *,
    changed_files: Sequence[tuple[str, str]] = (),
    diff_text: str = "",
    branches: Sequence[str] = (),
    labels: Sequence[str] = (),
    enforce_immutable_rails: bool = False,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    try:
        ir = _load_immutable_rails()
    except ImportError as exc:
        return (
            False,
            [
                {
                    "violation_code": "NC-RAIL-IMPORT",
                    "target": "fractalpus.rsi.immutable_rails",
                    "reason": f"immutable_rails import failed (fail-closed): {exc}",
                    "exit_code": 3,
                }
            ],
        )

    required_attrs = (
        "IMMUTABLE_RAIL_EXIT_CODE",
        "ImmutableRailViolation",
        "assert_mutation_allowed",
        "check_diff_immutable",
    )
    missing = [attr for attr in required_attrs if not hasattr(ir, attr)]
    if missing:
        return (
            False,
            [
                {
                    "violation_code": "NC-RAIL-IMPORT",
                    "target": "fractalpus.rsi.immutable_rails",
                    "reason": f"immutable_rails missing required attributes (fail-closed): {', '.join(missing)}",
                    "exit_code": 3,
                }
            ],
        )

    is_rsi = bool(enforce_immutable_rails) or _is_autonomous_rsi_pr(branches=branches, labels=labels)
    target_paths = [rel for status, rel in changed_files if not str(status).upper().startswith("D")]
    deleted_paths = [rel for status, rel in changed_files if str(status).upper().startswith("D")]

    try:
        if is_rsi:
            ir.assert_mutation_allowed(
                target_paths,
                diff_text=diff_text,
                deleted_paths=deleted_paths,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )
        elif diff_text:
            ir.check_diff_immutable(
                "__pr_diff__",
                diff_text,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )
    except ir.ImmutableRailViolation as exc:
        return (
            False,
            [
                {
                    "violation_code": exc.violation_code,
                    "target": exc.target,
                    "reason": exc.reason,
                    "exit_code": int(getattr(exc, "exit_code", ir.IMMUTABLE_RAIL_EXIT_CODE)),
                    "details": dict(getattr(exc, "details", {}) or {}),
                }
            ],
        )
    return True, []

# High-risk security and orchestration paths requiring adversarial review under --risk-gate.
HIGH_RISK_EXACT_FILES: frozenset[str] = frozenset({
    "scripts/fractalpus_cli.py",
    "scripts/org_bus.py",
    "scripts/config_loader.py",
    "scripts/pcp_engine.py",
    "scripts/invoke_astra_portable.py",
    "scripts/merge_train.py",
    "scripts/rsi_propose.py",
    "fractalpus/rsi/immutable_rails.py",
    "fractalpus/rsi/autopr.py",
    "fractalpus/rsi/cli.py",
    "fractalpus/rsi/loop.py",
    "fractalpus/rsi/daemon.py",
    "fractalpus/rsi/reflective_mutator.py",
    "fractalpus/rsi/ephemeral_promoter.py",
    "fractalpus/eval_firewall.py",
    "fractalpus/holdout_gate.py",
    "benchmarks/frontier_holdout_pack.json",
    "AGENTS.md",
    "fractalpus.config.json",
    ".ops/fractalpus.json",
    ".github/workflows/ci.yml",
    "contract.sha256",
    "pyproject.toml",
})
HIGH_RISK_PREFIXES: tuple[str, ...] = (
    "hooks/",
)

_DEFAULT_GEAR_RANKS: dict[str, int] = {
    "eco": 10,
    "cruise": 20,
    "high": 30,
    "overdrive": 40,
}
_AUTO_ON_GEARS: frozenset[str] = frozenset({"high", "overdrive", "full-effort"})
_DEFAULT_ASTRA_MODEL = "gpt-6.3-astra"
_DEFAULT_ASTRA_EFFORT = "xhigh"

_EXCLUDED_WALK_DIRS: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    ".tox",
    ".mypy_cache",
})

_TAIL_MAX_CHARS = 2000
_MAX_REF_LIST = 10
_GIT_IDENTITY_ARGS: tuple[str, ...] = (
    "-c", "user.name=merge-train",
    "-c", "user.email=merge-train@local",
)


@dataclass(frozen=True)
class ParamInfo:
    name: str
    has_default: bool
    default_repr: str | None


@dataclass(frozen=True)
class FuncSignature:
    name: str
    is_async: bool
    posonlyargs: tuple[ParamInfo, ...]
    args: tuple[ParamInfo, ...]
    vararg: str | None
    kwonlyargs: tuple[ParamInfo, ...]
    kwarg: str | None

    def format_compact(self) -> str:
        parts: list[str] = []
        for p in self.posonlyargs:
            parts.append(f"{p.name}={p.default_repr}" if p.has_default else p.name)
        if self.posonlyargs:
            parts.append("/")
        for p in self.args:
            parts.append(f"{p.name}={p.default_repr}" if p.has_default else p.name)
        if self.vararg:
            parts.append(f"*{self.vararg}")
        elif self.kwonlyargs:
            parts.append("*")
        for p in self.kwonlyargs:
            parts.append(f"{p.name}={p.default_repr}" if p.has_default else p.name)
        if self.kwarg:
            parts.append(f"**{self.kwarg}")
        prefix = "async def" if self.is_async else "def"
        return f"{prefix} {self.name}({', '.join(parts)})"


@dataclass
class ClassInfo:
    name: str
    methods: dict[str, FuncSignature] = field(default_factory=dict)


@dataclass
class CliSurface:
    subcommands: set[str] = field(default_factory=set)
    flags: set[str] = field(default_factory=set)


@dataclass
class ModuleSurface:
    functions: dict[str, FuncSignature] = field(default_factory=dict)
    classes: dict[str, ClassInfo] = field(default_factory=dict)
    cli: CliSurface = field(default_factory=CliSurface)


@dataclass
class EvalResult:
    passed: bool
    failure_stage: str | None = None
    ast_findings: list[dict[str, Any]] = field(default_factory=list)
    risk_score: int = 0
    high_risk_files: list[str] = field(default_factory=list)
    risk_gate_result: dict[str, Any] = field(default_factory=dict)
    test_returncode: int | None = None
    test_stdout_tail: str = ""
    test_stderr_tail: str = ""
    conflict_files: list[str] = field(default_factory=list)
    error_summary: str = ""
    ref_name: str = ""
    worktree_path: str = ""
    crosscheck_result: dict[str, Any] = field(default_factory=dict)
    astra_audit_result: dict[str, Any] = field(default_factory=dict)
    jev_pr_risk_result: dict[str, Any] | None = None
    immutable_rail_violations: list[dict[str, Any]] = field(default_factory=list)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tail(text: str | None, max_chars: int = _TAIL_MAX_CHARS) -> str:
    if not text:
        return ""
    if len(text) <= max_chars:
        return text
    return text[-max_chars:]


def _norm_rel(path: str) -> str:
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _cmd_from_argv(argv: Sequence[str]) -> str:
    """Format an argv sequence safely for shell execution on Windows and POSIX."""
    if os.name == "nt":
        return subprocess.list2cmdline(list(argv))
    return shlex.join(list(argv))


def _run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    check: bool = False,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"git {' '.join(args)} failed (rc={proc.returncode}): {detail}")
    return proc


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    """Terminate a process and all descendants in its process group."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=15,
                check=False,
            )
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass


def _split_cmd_argv(cmd: str | Sequence[str]) -> list[str]:
    """Split a command string or sequence into an argv list for `shell=False` execution."""
    if not isinstance(cmd, str):
        argv = [str(part) for part in cmd]
    elif os.name == "nt":
        # Parse Windows CommandLineToArgvW / subprocess.list2cmdline quoting rules.
        argv = []
        i = 0
        n = len(cmd)
        while i < n:
            while i < n and cmd[i] in (" ", "\t"):
                i += 1
            if i >= n:
                break
            arg_chars: list[str] = []
            in_quotes = False
            while i < n:
                bs_count = 0
                while i < n and cmd[i] == "\\":
                    bs_count += 1
                    i += 1
                if i < n and cmd[i] == '"':
                    arg_chars.append("\\" * (bs_count // 2))
                    if bs_count % 2 == 0:
                        if in_quotes and i + 1 < n and cmd[i + 1] == '"':
                            arg_chars.append('"')
                            i += 1
                        else:
                            in_quotes = not in_quotes
                    else:
                        arg_chars.append('"')
                    i += 1
                else:
                    arg_chars.append("\\" * bs_count)
                    if i >= n or (not in_quotes and cmd[i] in (" ", "\t")):
                        break
                    arg_chars.append(cmd[i])
                    i += 1
            argv.append("".join(arg_chars))
    else:
        argv = shlex.split(cmd, posix=True)

    if argv and os.name == "nt":
        resolved = shutil.which(argv[0])
        if resolved:
            argv[0] = resolved
    return argv


def _run_cmd_with_pg_kill(
    cmd: str | Sequence[str],
    *,
    cwd: Path,
    timeout: int = 300,
    extra_env: dict[str, str] | None = None,
    shell: bool = False,
    tail_output: bool = True,
    stream_output: bool = False,
) -> tuple[int, str, str]:
    """Run a command in its own process group with shell=False and kill the entire tree on timeout."""
    del shell  # Always enforce shell=False.
    argv = _split_cmd_argv(cmd)
    if not argv:
        return 2, "", "[merge_train] empty command"
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    if stream_output:
        env["PYTHONUNBUFFERED"] = "1"
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "shell": False,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(argv, **popen_kwargs)
    if stream_output:
        out_chunks: list[str] = []
        err_chunks: list[str] = []
        write_lock = threading.Lock()

        def _pump(pipe: Any, chunks: list[str]) -> None:
            if pipe is None:
                return
            try:
                for line in pipe:
                    chunks.append(line)
                    with write_lock:
                        sys.stderr.write(line)
                        sys.stderr.flush()
            except Exception:
                pass
            finally:
                try:
                    pipe.close()
                except Exception:
                    pass

        t_out = threading.Thread(target=_pump, args=(proc.stdout, out_chunks), daemon=True)
        t_err = threading.Thread(target=_pump, args=(proc.stderr, err_chunks), daemon=True)
        t_out.start()
        t_err.start()
        try:
            rc = proc.wait(timeout=timeout)
            t_out.join(timeout=5)
            t_err.join(timeout=5)
            out_s = "".join(out_chunks)
            err_s = "".join(err_chunks)
            if tail_output:
                return rc, _tail(out_s), _tail(err_s)
            return rc, out_s, err_s
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            out_s = "".join(out_chunks)
            err_s = "".join(err_chunks)
            suffix = f"\n[merge_train] command timed out after {timeout}s"
            if tail_output:
                return 124, _tail(out_s), _tail(err_s + suffix)
            return 124, out_s, err_s + suffix

    try:
        out, err = proc.communicate(timeout=timeout)
        if tail_output:
            return proc.returncode, _tail(out), _tail(err)
        return proc.returncode, out or "", err or ""
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            out, err = "", ""
        out_s = out.decode("utf-8", errors="replace") if isinstance(out, bytes) else (out or "")
        err_s = err.decode("utf-8", errors="replace") if isinstance(err, bytes) else (err or "")
        suffix = f"\n[merge_train] command timed out after {timeout}s"
        if tail_output:
            return 124, _tail(out_s), _tail(err_s + suffix)
        return 124, out_s, err_s + suffix


def _run_shell_cmd(
    cmd: str,
    *,
    cwd: Path,
    timeout: int = 300,
    extra_env: dict[str, str] | None = None,
    stream_output: bool = False,
) -> tuple[int, str, str]:
    return _run_cmd_with_pg_kill(
        cmd,
        cwd=cwd,
        timeout=timeout,
        extra_env=extra_env,
        shell=False,
        tail_output=True,
        stream_output=stream_output,
    )


def _safe_unparse(node: ast.AST | None) -> str | None:
    if node is None:
        return None
    try:
        return ast.unparse(node)
    except Exception:
        return "<expr>"


def _extract_func_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> FuncSignature:
    args_node = node.args
    pos_all = list(args_node.posonlyargs) + list(args_node.args)
    defaults = list(args_node.defaults)
    pad = len(pos_all) - len(defaults)
    default_map: dict[int, ast.expr | None] = {}
    for idx in range(len(pos_all)):
        default_map[idx] = defaults[idx - pad] if idx >= pad else None

    posonly_info: list[ParamInfo] = []
    for idx, arg in enumerate(args_node.posonlyargs):
        dnode = default_map[idx]
        posonly_info.append(ParamInfo(arg.arg, dnode is not None, _safe_unparse(dnode)))

    reg_info: list[ParamInfo] = []
    offset = len(args_node.posonlyargs)
    for idx, arg in enumerate(args_node.args):
        dnode = default_map[offset + idx]
        reg_info.append(ParamInfo(arg.arg, dnode is not None, _safe_unparse(dnode)))

    kwonly_info: list[ParamInfo] = []
    for arg, dnode in zip(args_node.kwonlyargs, args_node.kw_defaults):
        kwonly_info.append(ParamInfo(arg.arg, dnode is not None, _safe_unparse(dnode)))

    return FuncSignature(
        name=node.name,
        is_async=isinstance(node, ast.AsyncFunctionDef),
        posonlyargs=tuple(posonly_info),
        args=tuple(reg_info),
        vararg=args_node.vararg.arg if args_node.vararg else None,
        kwonlyargs=tuple(kwonly_info),
        kwarg=args_node.kwarg.arg if args_node.kwarg else None,
    )


def _extract_str_constant(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _extract_cli_surface(tree: ast.AST) -> CliSurface:
    cli = CliSurface()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr == "add_parser":
            cmd: str | None = None
            if node.args:
                cmd = _extract_str_constant(node.args[0])
            if cmd is None:
                for kw in node.keywords:
                    if kw.arg == "name":
                        cmd = _extract_str_constant(kw.value)
                        break
            if cmd:
                cli.subcommands.add(cmd)
            for kw in node.keywords:
                if kw.arg == "aliases" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                    for elt in kw.value.elts:
                        alias = _extract_str_constant(elt)
                        if alias:
                            cli.subcommands.add(alias)
        elif func.attr == "add_argument":
            for pos_arg in node.args:
                val = _extract_str_constant(pos_arg)
                if val and val.startswith("-"):
                    cli.flags.add(val)
    return cli


def extract_module_surface(source: str) -> ModuleSurface:
    """Parse Python source into public functions, classes/methods, and argparse CLI surface."""
    tree = ast.parse(source)
    surface = ModuleSurface(cli=_extract_cli_surface(tree))
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not stmt.name.startswith("_"):
                surface.functions[stmt.name] = _extract_func_signature(stmt)
        elif isinstance(stmt, ast.ClassDef):
            if not stmt.name.startswith("_"):
                cls_info = ClassInfo(name=stmt.name)
                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if not item.name.startswith("_") or item.name == "__init__":
                            cls_info.methods[item.name] = _extract_func_signature(item)
                surface.classes[stmt.name] = cls_info
    return surface


def _compare_signatures(old: FuncSignature, new: FuncSignature) -> list[str]:
    """Return human-readable breaking signature changes from old -> new."""
    reasons: list[str] = []
    if old.is_async != new.is_async:
        reasons.append(
            f"async mismatch ({'async def' if old.is_async else 'def'} -> {'async def' if new.is_async else 'def'})"
        )

    old_pos = list(old.posonlyargs) + list(old.args)
    new_pos = list(new.posonlyargs) + list(new.args)
    old_pos_by_name = {p.name: (i, p) for i, p in enumerate(old_pos)}
    new_pos_by_name = {p.name: (i, p) for i, p in enumerate(new_pos)}

    # Check positional arity and parameter renames/removals/defaults.
    if len(new_pos) < len(old_pos):
        missing = [p.name for p in old_pos if p.name not in new_pos_by_name]
        if missing:
            reasons.append(f"removed parameter(s): {', '.join(missing)}")
        else:
            reasons.append(f"positional arity decreased ({len(old_pos)} -> {len(new_pos)})")
    else:
        for i, old_p in enumerate(old_pos):
            new_p = new_pos[i]
            if old_p.name != new_p.name:
                reasons.append(f"parameter #{i + 1} renamed ('{old_p.name}' -> '{new_p.name}')")
            elif old_p.has_default and not new_p.has_default:
                reasons.append(f"parameter '{old_p.name}' became required (default removed)")
            elif old_p.has_default and new_p.has_default and old_p.default_repr != new_p.default_repr:
                reasons.append(
                    f"parameter '{old_p.name}' default changed ({old_p.default_repr} -> {new_p.default_repr})"
                )
        for new_p in new_pos[len(old_pos):]:
            if not new_p.has_default:
                reasons.append(f"added required parameter '{new_p.name}'")

    # Check positional-only promotion breaking keyword callers (including kwonly -> posonly).
    old_posonly_names = {p.name for p in old.posonlyargs}
    new_posonly_names = {p.name for p in new.posonlyargs}
    old_kw = {p.name: p for p in old.kwonlyargs}
    new_kw = {p.name: p for p in new.kwonlyargs}
    old_kw_capable = set(old_pos_by_name) | set(old_kw)
    newly_posonly = sorted((new_posonly_names - old_posonly_names) & old_kw_capable)
    if newly_posonly:
        reasons.append(f"parameter(s) became positional-only: {', '.join(newly_posonly)}")

    # Check keyword-only parameters (including kwonly -> positional migration).
    for name, old_p in sorted(old_kw.items()):
        if name not in new_kw and name not in new_pos_by_name:
            reasons.append(f"removed keyword-only parameter '{name}'")
        elif name in new_kw:
            new_p = new_kw[name]
            if old_p.has_default and not new_p.has_default:
                reasons.append(f"keyword-only parameter '{name}' became required")
            elif old_p.has_default and new_p.has_default and old_p.default_repr != new_p.default_repr:
                reasons.append(
                    f"keyword-only parameter '{name}' default changed ({old_p.default_repr} -> {new_p.default_repr})"
                )
        elif name in new_pos_by_name:
            _, new_p = new_pos_by_name[name]
            if old_p.has_default and not new_p.has_default:
                reasons.append(f"keyword-only parameter '{name}' became required")
            elif old_p.has_default and new_p.has_default and old_p.default_repr != new_p.default_repr:
                reasons.append(
                    f"keyword-only parameter '{name}' default changed ({old_p.default_repr} -> {new_p.default_repr})"
                )
    for name, new_p in sorted(new_kw.items()):
        if name not in old_kw and name not in old_pos_by_name and not new_p.has_default:
            reasons.append(f"added required keyword-only parameter '{name}'")

    # Check variadics.
    if old.vararg is not None and new.vararg is None:
        reasons.append(f"removed *{old.vararg}")
    if old.kwarg is not None and new.kwarg is None:
        reasons.append(f"removed **{old.kwarg}")

    return reasons


def _module_name_candidates(rel_path: str) -> set[str]:
    norm = _norm_rel(rel_path)
    if not norm.endswith(".py"):
        return set()
    no_ext = norm[:-3]
    parts = [p for p in no_ext.split("/") if p]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return set()
    cands: set[str] = {parts[-1], ".".join(parts)}
    for i in range(1, len(parts)):
        cands.add(".".join(parts[i:]))
    return cands


def _build_repo_reference_index(
    repo_dir: Path,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Scan all .py files in repo_dir for symbol and module references.

    Returns:
        symbol_refs: mapping symbol name -> set of rel_paths referencing/importing it.
        module_refs: mapping module/dotted name -> set of rel_paths importing it.
    """
    symbol_refs: dict[str, set[str]] = {}
    module_refs: dict[str, set[str]] = {}

    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = [d for d in dirs if d not in _EXCLUDED_WALK_DIRS]
        for fname in files:
            if not fname.endswith(".py"):
                continue
            fpath = Path(root) / fname
            rel = _norm_rel(str(fpath.relative_to(repo_dir)))
            try:
                src = fpath.read_text(encoding="utf-8", errors="replace")
                tree = ast.parse(src, filename=rel)
            except (OSError, SyntaxError):
                continue

            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    if node.module:
                        module_refs.setdefault(node.module, set()).add(rel)
                        stem = node.module.rsplit(".", 1)[-1]
                        module_refs.setdefault(stem, set()).add(rel)
                    for alias in node.names:
                        if alias.name != "*":
                            symbol_refs.setdefault(alias.name, set()).add(rel)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        module_refs.setdefault(alias.name, set()).add(rel)
                        stem = alias.name.rsplit(".", 1)[-1]
                        module_refs.setdefault(stem, set()).add(rel)
                        symbol_refs.setdefault(stem, set()).add(rel)
                elif isinstance(node, ast.Name):
                    symbol_refs.setdefault(node.id, set()).add(rel)
                elif isinstance(node, ast.Attribute):
                    symbol_refs.setdefault(node.attr, set()).add(rel)

    return symbol_refs, module_refs


def _other_refs(mapping: dict[str, set[str]], name: str, self_rel: str) -> list[str]:
    refs = mapping.get(name, set())
    return sorted(r for r in refs if r != self_rel)[:_MAX_REF_LIST]


def _get_changed_files_status(wt_path: Path, base_sha: str) -> list[tuple[str, str]]:
    """Return list of (status, norm_rel_path) changed between base_sha and HEAD."""
    proc = _run_git(
        ["-c", "core.quotepath=false", "diff", "--name-status", "--no-renames", base_sha, "HEAD"],
        cwd=wt_path,
        check=True,
    )
    out: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        if len(parts) == 2:
            status, rel = parts[0].strip(), _norm_rel(parts[1].strip())
            out.append((status, rel))
    return out


def _read_git_blob(wt_path: Path, rev: str, rel_path: str) -> str | None:
    proc = _run_git(["show", f"{rev}:{rel_path}"], cwd=wt_path, check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout


_POLYGLOT_EXT_TO_FAMILY: dict[str, str] = {
    ".ts": "js_ts",
    ".tsx": "js_ts",
    ".js": "js_ts",
    ".jsx": "js_ts",
    ".mjs": "js_ts",
    ".cjs": "js_ts",
    ".rs": "rust",
    ".go": "go",
}
_JS_COMMENT_OR_STRING_RE = re.compile(
    r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`)'
    r"|//[^\n]*"
    r"|/\*[\s\S]*?\*/"
)
_GO_COMMENT_OR_STRING_RE = re.compile(
    r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`[^`]*`)'
    r"|//[^\n]*"
    r"|/\*[\s\S]*?\*/"
)
_JS_ID = r"[$A-Za-z_][$A-Za-z0-9_]*"
_JS_EXPORT_FUNC_RE = re.compile(
    rf"(?<![$A-Za-z0-9_])export\s+(?:default\s+)?(?:async\s+)?function\s+({_JS_ID})"
)
_JS_EXPORT_CLASS_RE = re.compile(
    rf"(?<![$A-Za-z0-9_])export\s+(?:default\s+)?(?:abstract\s+)?class\s+({_JS_ID})"
)
_JS_EXPORT_DECL_RE = re.compile(
    rf"(?<![$A-Za-z0-9_])export\s+(?:default\s+)?(?:const|let|var|interface|type|enum)\s+({_JS_ID})"
)
_JS_EXPORT_BRACE_RE = re.compile(
    r"(?<![$A-Za-z0-9_])export(?:\s+type)?\s*\{([^}]*)\}", re.DOTALL
)
_JS_EXPORT_DEFAULT_RE = re.compile(
    r"(?<![$A-Za-z0-9_])export\s+default(?![$A-Za-z0-9_])"
)
_JS_DEFAULT_IMPORT_RE = re.compile(
    r"(?<![$A-Za-z0-9_])(?:"
    + r"import\s+(?:type\s+)?" + _JS_ID + r"\s*(?:,\s*(?:\{[^}]*\}|\*\s+as\s+" + _JS_ID + r"))?"
    + r"|(?:import|export)(?:\s+type)?\s*\{[^}]*(?<![$A-Za-z0-9_])default(?:\s+as\s+" + _JS_ID + r")?(?![$A-Za-z0-9_])[^}]*\}"
    + r")\s*from\s*['\"]([^'\"]+)['\"]",
    re.DOTALL,
)
_JS_IDENT_RE = re.compile(rf"^{_JS_ID}$")
_RUST_PUB_EXPORT_RE = re.compile(
    r"\bpub\s+(?:async\s+|unsafe\s+|const\s+)*(?:fn|struct|enum|trait|type)\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_GO_EXPORT_FUNC_RE = re.compile(
    r"^func\s+(?:\([^)]*\)\s*)?([A-Z][A-Za-z0-9_]*)\s*(?:\[|\()", re.MULTILINE
)
_GO_EXPORT_TYPE_RE = re.compile(r"^type\s+([A-Z][A-Za-z0-9_]*)\b", re.MULTILINE)


def _polyglot_family(rel_path: str) -> str | None:
    _, ext = os.path.splitext(rel_path)
    return _POLYGLOT_EXT_TO_FAMILY.get(ext.lower())


def _strip_c_style_comments(src: str, family: str) -> str:
    """Strip // and /* */ comments while preserving string literals and newlines."""
    pattern = _GO_COMMENT_OR_STRING_RE if family == "go" else _JS_COMMENT_OR_STRING_RE

    def _repl(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            return match.group(1)
        return re.sub(r"[^\n]", " ", match.group(0))

    return pattern.sub(_repl, src)


def _strip_comments_and_strings(src: str, family: str) -> str:
    """Strip // and /* */ comments and mask string literals while preserving newlines."""
    pattern = _GO_COMMENT_OR_STRING_RE if family == "go" else _JS_COMMENT_OR_STRING_RE

    def _repl(match: re.Match[str]) -> str:
        return re.sub(r"[^\n]", " ", match.group(0))

    return pattern.sub(_repl, src)


def _js_target_stems(rel_path: str) -> set[str]:
    norm = _norm_rel(rel_path)
    no_ext = os.path.splitext(norm)[0]
    parts = [p for p in no_ext.split("/") if p]
    if not parts:
        return set()
    stems = {parts[-1]}
    if parts[-1] == "index" and len(parts) >= 2:
        stems.add(parts[-2])
    return stems


def _js_has_default_import(ref_src: str, target_rel: str, ref_rel: str) -> bool:
    stems = _js_target_stems(target_rel)
    target_norm = _norm_rel(target_rel)
    target_dir = os.path.dirname(target_norm)
    ref_dir = os.path.dirname(_norm_rel(ref_rel))
    target_is_index = os.path.basename(target_norm).rsplit(".", 1)[0] == "index"
    for match in _JS_DEFAULT_IMPORT_RE.finditer(ref_src):
        spec = match.group(1).strip().replace("\\", "/")
        if target_is_index and spec in (".", "./") and ref_dir == target_dir:
            return True
        spec_no_ext = re.sub(r"\.(?:[cm]?[jt]sx?)$", "", spec.rstrip("/"))
        spec_stem = spec_no_ext.rsplit("/", 1)[-1]
        if spec_stem in stems:
            return True
    return False


def _extract_polyglot_exports(src: str, family: str) -> set[str]:
    """Extract exported symbol names from JS/TS, Rust, or Go source using stdlib regex."""
    exports: set[str] = set()
    if family == "js_ts":
        cleaned = _strip_comments_and_strings(src, family)
        for rx in (_JS_EXPORT_FUNC_RE, _JS_EXPORT_CLASS_RE, _JS_EXPORT_DECL_RE):
            exports.update(rx.findall(cleaned))
        if _JS_EXPORT_DEFAULT_RE.search(cleaned):
            exports.add("default")
        for block in _JS_EXPORT_BRACE_RE.findall(cleaned):
            for raw_item in block.split(","):
                item = re.sub(r"^type\s+", "", raw_item.strip()).strip()
                if not item:
                    continue
                parts = re.split(r"\s+as\s+", item, maxsplit=1)
                name = parts[-1].strip()
                if _JS_IDENT_RE.match(name):
                    exports.add(name)
    elif family == "rust":
        cleaned = _strip_c_style_comments(src, family)
        exports.update(_RUST_PUB_EXPORT_RE.findall(cleaned))
    elif family == "go":
        cleaned = _strip_c_style_comments(src, family)
        exports.update(_GO_EXPORT_FUNC_RE.findall(cleaned))
        exports.update(_GO_EXPORT_TYPE_RE.findall(cleaned))
    return exports


def _collect_family_sources(repo_dir: Path, family: str) -> dict[str, str]:
    """Read and comment-strip all non-excluded files belonging to a language family."""
    sources: dict[str, str] = {}
    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = [d for d in dirs if d not in _EXCLUDED_WALK_DIRS]
        for fname in files:
            if _polyglot_family(fname) != family:
                continue
            fpath = Path(root) / fname
            rel = _norm_rel(str(fpath.relative_to(repo_dir)))
            try:
                raw = fpath.read_text(encoding="utf-8", errors="replace")
            except (OSError, UnicodeDecodeError):
                continue
            sources[rel] = _strip_c_style_comments(raw, family)
    return sources


def validate_ast_drift(wt_path: Path, base_sha: str) -> list[dict[str, Any]]:
    """Compare Python and polyglot files modified/deleted between base_sha and HEAD for breaking drift."""
    changed = _get_changed_files_status(wt_path, base_sha)
    py_changed = [(st, rel) for st, rel in changed if rel.endswith(".py") and st in ("M", "D", "A")]
    poly_changed = [
        (st, rel, fam)
        for st, rel in changed
        if st in ("M", "D") and (fam := _polyglot_family(rel)) is not None
    ]
    if not py_changed and not poly_changed:
        return []

    findings: list[dict[str, Any]] = []
    symbol_refs: dict[str, set[str]] = {}
    module_refs: dict[str, set[str]] = {}
    if py_changed:
        symbol_refs, module_refs = _build_repo_reference_index(wt_path)

    for status, rel in py_changed:
        if status == "A":
            new_path = wt_path / rel
            if new_path.is_file():
                try:
                    ast.parse(new_path.read_text(encoding="utf-8"), filename=rel)
                except SyntaxError as exc:
                    findings.append({
                        "file": rel,
                        "symbol": "<module>",
                        "kind": "syntax_error",
                        "detail": f"SyntaxError at line {exc.lineno}: {exc.msg}",
                        "references": [],
                    })
            continue

        base_src = _read_git_blob(wt_path, base_sha, rel)
        if base_src is None:
            continue
        try:
            base_surface = extract_module_surface(base_src)
        except SyntaxError:
            # Cannot meaningfully diff an unparseable base file.
            continue

        if status == "D":
            mod_refs: set[str] = set()
            for cand in _module_name_candidates(rel):
                mod_refs.update(r for r in module_refs.get(cand, set()) if r != rel)
            if mod_refs:
                findings.append({
                    "file": rel,
                    "symbol": rel,
                    "kind": "removed_module",
                    "detail": f"module '{rel}' was deleted while still imported by {', '.join(sorted(mod_refs)[:_MAX_REF_LIST])}",
                    "references": sorted(mod_refs)[:_MAX_REF_LIST],
                })
            for fn_name in sorted(base_surface.functions):
                refs = _other_refs(symbol_refs, fn_name, rel)
                if refs:
                    findings.append({
                        "file": rel,
                        "symbol": fn_name,
                        "kind": "removed_symbol",
                        "detail": f"public function '{fn_name}' removed with deleted module; still referenced in {', '.join(refs)}",
                        "references": refs,
                    })
            for cls_name in sorted(base_surface.classes):
                refs = _other_refs(symbol_refs, cls_name, rel)
                if refs:
                    findings.append({
                        "file": rel,
                        "symbol": cls_name,
                        "kind": "removed_symbol",
                        "detail": f"public class '{cls_name}' removed with deleted module; still referenced in {', '.join(refs)}",
                        "references": refs,
                    })
            continue

        # Status == "M"
        new_path = wt_path / rel
        if not new_path.is_file():
            continue
        new_src = new_path.read_text(encoding="utf-8", errors="replace")
        try:
            new_surface = extract_module_surface(new_src)
        except SyntaxError as exc:
            findings.append({
                "file": rel,
                "symbol": "<module>",
                "kind": "syntax_error",
                "detail": f"SyntaxError at line {exc.lineno}: {exc.msg}",
                "references": [],
            })
            continue

        # 1. Public top-level functions: removals & signature drift.
        for fn_name, old_sig in sorted(base_surface.functions.items()):
            if fn_name not in new_surface.functions:
                refs = _other_refs(symbol_refs, fn_name, rel)
                if refs:
                    findings.append({
                        "file": rel,
                        "symbol": fn_name,
                        "kind": "removed_symbol",
                        "detail": f"public function '{fn_name}' was removed/renamed; still referenced in {', '.join(refs)}",
                        "references": refs,
                    })
            else:
                new_sig = new_surface.functions[fn_name]
                reasons = _compare_signatures(old_sig, new_sig)
                if reasons:
                    refs = _other_refs(symbol_refs, fn_name, rel)
                    findings.append({
                        "file": rel,
                        "symbol": fn_name,
                        "kind": "signature_changed",
                        "detail": f"{'; '.join(reasons)} (base: {old_sig.format_compact()}, head: {new_sig.format_compact()})",
                        "references": refs,
                    })

        # 2. Public classes & methods: removals & signature drift.
        for cls_name, old_cls in sorted(base_surface.classes.items()):
            if cls_name not in new_surface.classes:
                refs = _other_refs(symbol_refs, cls_name, rel)
                if refs:
                    findings.append({
                        "file": rel,
                        "symbol": cls_name,
                        "kind": "removed_symbol",
                        "detail": f"public class '{cls_name}' was removed/renamed; still referenced in {', '.join(refs)}",
                        "references": refs,
                    })
                continue
            new_cls = new_surface.classes[cls_name]
            for m_name, old_sig in sorted(old_cls.methods.items()):
                qual = f"{cls_name}.{m_name}"
                if m_name not in new_cls.methods:
                    refs = _other_refs(symbol_refs, m_name, rel)
                    if refs:
                        findings.append({
                            "file": rel,
                            "symbol": qual,
                            "kind": "removed_method",
                            "detail": f"public method '{qual}' was removed/renamed; still referenced in {', '.join(refs)}",
                            "references": refs,
                        })
                else:
                    new_sig = new_cls.methods[m_name]
                    reasons = _compare_signatures(old_sig, new_sig)
                    if reasons:
                        lookup = cls_name if m_name == "__init__" else m_name
                        refs = _other_refs(symbol_refs, lookup, rel)
                        findings.append({
                            "file": rel,
                            "symbol": qual,
                            "kind": "signature_changed",
                            "detail": f"{'; '.join(reasons)} (base: {old_sig.format_compact()}, head: {new_sig.format_compact()})",
                            "references": refs,
                        })

        # 3. Argparse CLI subcommands & flags.
        for subcmd in sorted(base_surface.cli.subcommands - new_surface.cli.subcommands):
            findings.append({
                "file": rel,
                "symbol": subcmd,
                "kind": "removed_cli_subcommand",
                "detail": f"argparse subcommand '{subcmd}' was removed or renamed",
                "references": [],
            })
        for flag in sorted(base_surface.cli.flags - new_surface.cli.flags):
            findings.append({
                "file": rel,
                "symbol": flag,
                "kind": "removed_cli_flag",
                "detail": f"argparse flag '{flag}' was removed or renamed",
                "references": [],
            })

    family_sources: dict[str, dict[str, str]] = {}
    for status, rel, family in poly_changed:
        base_src = _read_git_blob(wt_path, base_sha, rel)
        if base_src is None:
            continue
        base_exports = _extract_polyglot_exports(base_src, family)
        if status == "D":
            new_exports: set[str] = set()
        else:
            new_path = wt_path / rel
            if not new_path.is_file():
                continue
            try:
                new_src = new_path.read_text(encoding="utf-8", errors="replace")
            except (OSError, UnicodeDecodeError):
                continue
            new_exports = _extract_polyglot_exports(new_src, family)
        removed = sorted(base_exports - new_exports)
        if not removed:
            continue
        if family not in family_sources:
            family_sources[family] = _collect_family_sources(wt_path, family)
        sources = family_sources[family]
        for sym in removed:
            if family == "js_ts" and sym == "default":
                other_files = [
                    ref_rel
                    for ref_rel, ref_src in sources.items()
                    if ref_rel != rel and _js_has_default_import(ref_src, rel, ref_rel)
                ]
            elif family == "js_ts":
                sym_re = re.compile(rf"(?<![$A-Za-z0-9_]){re.escape(sym)}(?![$A-Za-z0-9_])")
                other_files = [
                    ref_rel
                    for ref_rel, ref_src in sources.items()
                    if ref_rel != rel and sym_re.search(ref_src)
                ]
            else:
                sym_re = re.compile(rf"\b{re.escape(sym)}\b")
                other_files = [
                    ref_rel
                    for ref_rel, ref_src in sources.items()
                    if ref_rel != rel and sym_re.search(ref_src)
                ]
            if other_files:
                refs = sorted(other_files)[:_MAX_REF_LIST]
                findings.append({
                    "file": rel,
                    "symbol": sym,
                    "kind": "removed_symbol",
                    "detail": f"exported symbol '{sym}' removed; still referenced in {', '.join(refs)}",
                    "references": refs,
                })

    return findings


def _glob_match_path(path: str, pattern: str) -> bool:
    """Pure stdlib path glob matcher supporting *, ?, **, **/, and /**."""
    norm_path = _norm_rel(path)
    norm_pat = _norm_rel(pattern)
    if not norm_pat:
        return False
    parts: list[str] = ["^"]
    i = 0
    n = len(norm_pat)
    while i < n:
        if norm_pat.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif norm_pat.startswith("/**", i):
            parts.append("(?:/.*)?")
            i += 3
        elif norm_pat.startswith("**", i):
            parts.append(".*")
            i += 2
        elif norm_pat[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif norm_pat[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(norm_pat[i]))
            i += 1
    parts.append("$")
    rx = "".join(parts)
    if "/" not in norm_pat:
        basename = norm_path.rsplit("/", 1)[-1]
        return bool(re.match(rx, norm_path) or re.match(rx, basename))
    return bool(re.match(rx, norm_path))


def _resolve_repo_default_test_cmd_raw(repo_root: Path) -> str | None:
    """Resolve merge_train.default_test_cmd from repo-local configs, distinguishing unset (None) from explicit ''."""
    for cfg_path in (
        repo_root / ".ops" / "fractalpus.local.json",
        repo_root / ".ops" / "fractalpus.json",
    ):
        data = _load_raw_json_config(cfg_path)
        mt = data.get("merge_train")
        if isinstance(mt, dict) and "default_test_cmd" in mt:
            val = mt["default_test_cmd"]
            if isinstance(val, str):
                return val.strip()
            return ""
    return None


def _resolve_repo_default_test_cmd(repo_root: Path) -> str:
    """Resolve merge_train.default_test_cmd from repo-local configs only.

    Precedence: .ops/fractalpus.local.json > .ops/fractalpus.json.
    Does not fall back to plugin-global defaults so unconfigured bare repos skip tests.
    """
    raw = _resolve_repo_default_test_cmd_raw(repo_root)
    return raw if raw is not None else ""


_SHELL_META_TOKENS: tuple[str, ...] = ("&&", "||", ";", "|", ">", "<", "`", "$(", "\n", "\r")
_PYTEST_QUIET_FLAGS: frozenset[str] = frozenset({"-q", "--quiet"})
_PYTHON_BASENAME_RE = re.compile(r"^python3\.\d+(?:\.exe)?$")
_PYTEST_SCAN_PRUNE_DIRS: frozenset[str] = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "target",
    "__pycache__",
})


def _is_standalone_default_pytest_cmd(cmd: str) -> bool:
    """Return True only if cmd is a plain default pytest invocation with optional -q/--quiet."""
    if not cmd or not cmd.strip():
        return False
    if any(tok in cmd for tok in _SHELL_META_TOKENS):
        return False
    try:
        tokens = shlex.split(cmd, posix=(os.name != "nt"))
    except ValueError:
        return False
    if os.name == "nt":
        stripped: list[str] = []
        for tok in tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                tok = tok[1:-1]
            stripped.append(tok)
        tokens = stripped
    if not tokens:
        return False
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        return False

    exe_name = Path(tokens[0]).name.lower()
    if exe_name in ("pytest", "pytest.exe"):
        return all(tok in _PYTEST_QUIET_FLAGS for tok in tokens[1:])

    is_python = exe_name in ("python", "python.exe", "python3", "python3.exe") or bool(
        _PYTHON_BASENAME_RE.match(exe_name)
    )
    if not is_python:
        try:
            is_python = Path(tokens[0]).resolve() == Path(sys.executable).resolve()
        except OSError:
            is_python = False
    if not is_python:
        return False

    idx = 1
    if idx < len(tokens) and tokens[idx] == "-B":
        idx += 1
    if idx + 1 >= len(tokens):
        return False
    if tokens[idx] != "-m" or tokens[idx + 1] != "pytest":
        return False
    return all(tok in _PYTEST_QUIET_FLAGS for tok in tokens[idx + 2 :])


def _dir_has_python_tests(d: Path) -> bool:
    """Return True if directory d contains at least one test_*.py or *_test.py file."""
    if not d.is_dir():
        return False
    for _root, dirs, files in os.walk(d):
        dirs[:] = [name for name in dirs if name not in _PYTEST_SCAN_PRUNE_DIRS]
        for fn in files:
            if fn.endswith(".py") and (fn.startswith("test_") or fn.endswith("_test.py")):
                return True
    return False


def _repo_has_pytest_config(wt_path: Path) -> bool:
    """Return True if wt_path declares pytest configuration or conftest files."""
    for rel in ("pytest.ini", "conftest.py", "tests/conftest.py"):
        if (wt_path / rel).is_file():
            return True
    markers = (
        ("pyproject.toml", "[tool.pytest"),
        ("setup.cfg", "[tool:pytest]"),
        ("tox.ini", "[pytest]"),
    )
    for rel, needle in markers:
        cfg_path = wt_path / rel
        if not cfg_path.is_file():
            continue
        try:
            text = cfg_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if needle in text.lower():
            return True
    return False


def _resolve_impacted_test_cmd(
    wt_path: Path,
    repo_root: Path,
    touched_files: Sequence[str],
    default_test_cmd: str | None,
) -> str:
    """Resolve an impacted pytest command via ci_router when --test-cmd is omitted."""
    if default_test_cmd == "":
        return ""
    if default_test_cmd and not _is_standalone_default_pytest_cmd(default_test_cmd):
        return default_test_cmd
    if (
        not default_test_cmd
        and not (repo_root / ".ops" / "fractalpus.json").is_file()
        and not _repo_has_pytest_config(wt_path)
        and not _dir_has_python_tests(wt_path / "tests")
    ):
        return ""
    try:
        ci_router = _load_sibling_module("ci_router", base_dir=Path(__file__).resolve().parent)
        result = ci_router.select_impacted_tests(wt_path, list(touched_files))
        if isinstance(result, dict) and not result.get("full_matrix_required"):
            raw_targets = result.get("pytest_targets") or []
            valid_targets: list[str] = []
            for target in raw_targets:
                if not isinstance(target, str) or not target.strip():
                    continue
                if default_test_cmd and target.strip() == "tests":
                    continue
                target_path = wt_path / target
                if not target_path.exists():
                    continue
                if not default_test_cmd:
                    if target_path.is_file():
                        if not target_path.name.endswith(".py"):
                            continue
                    elif target_path.is_dir():
                        if not (_dir_has_python_tests(target_path) or _repo_has_pytest_config(wt_path)):
                            continue
                    else:
                        continue
                valid_targets.append(target)
            if valid_targets:
                return _cmd_from_argv([sys.executable, "-B", "-m", "pytest", "-q", *valid_targets])
    except Exception:
        pass
    if default_test_cmd:
        return default_test_cmd
    if _dir_has_python_tests(wt_path / "tests") or _repo_has_pytest_config(wt_path):
        return _cmd_from_argv([sys.executable, "-B", "-m", "pytest", "-q"])
    return ""


def _resolve_configured_high_risk_globs(repo_root: Path) -> list[str] | None:
    """Resolve merge_train.high_risk_globs from config_loader or local JSON configs."""
    try:
        config_loader = _load_sibling_module("config_loader", base_dir=Path(__file__).resolve().parent)
        cfg = config_loader.load_config(cwd=repo_root) if hasattr(config_loader, "load_config") else None
        if isinstance(cfg, dict):
            mt = cfg.get("merge_train")
            if isinstance(mt, dict) and "high_risk_globs" in mt:
                raw_globs = mt["high_risk_globs"]
                if isinstance(raw_globs, (list, tuple)):
                    return [g for g in raw_globs if isinstance(g, str) and g.strip()]
            return None
    except Exception:
        pass

    for cfg_path in (
        repo_root / ".ops" / "fractalpus.local.json",
        repo_root / ".ops" / "fractalpus.json",
        repo_root / "fractalpus.config.json",
    ):
        data = _load_raw_json_config(cfg_path)
        mt = data.get("merge_train")
        if isinstance(mt, dict) and "high_risk_globs" in mt:
            raw_globs = mt["high_risk_globs"]
            if isinstance(raw_globs, (list, tuple)):
                return [g for g in raw_globs if isinstance(g, str) and g.strip()]
    return None


def assess_risk(
    touched_files: Sequence[str],
    *,
    high_risk_globs: Sequence[str] | None = None,
    repo_root: Path | None = None,
) -> tuple[int, list[str]]:
    """Score touched files against configured high-risk globs or legacy Fractalpus paths."""
    effective_globs: list[str] | None = None
    if high_risk_globs is not None:
        effective_globs = [g for g in high_risk_globs if isinstance(g, str) and g.strip()]
    elif repo_root is not None:
        effective_globs = _resolve_configured_high_risk_globs(repo_root)

    if effective_globs is not None:
        if not effective_globs:
            return 0, []
        high_risk = {
            norm
            for raw in touched_files
            if (norm := _norm_rel(raw)) and any(_glob_match_path(norm, g) for g in effective_globs)
        }
        ordered = sorted(high_risk)
        return len(ordered), ordered

    if repo_root is not None and not (
        any((repo_root / p).exists() for p in HIGH_RISK_EXACT_FILES if p.startswith("scripts/"))
        or any((repo_root / p.rstrip("/")).is_dir() for p in HIGH_RISK_PREFIXES)
    ):
        return 0, []

    high_risk_legacy: set[str] = set()
    for raw in touched_files:
        norm = _norm_rel(raw)
        if norm in HIGH_RISK_EXACT_FILES or any(norm.startswith(p) for p in HIGH_RISK_PREFIXES):
            high_risk_legacy.add(norm)
    ordered = sorted(high_risk_legacy)
    return len(ordered), ordered


def _default_worktree_root(repo_root: Path) -> Path:
    parent = repo_root.parent
    # Keep worktrees on the same drive/filesystem as repo_root whenever possible.
    if parent != repo_root and parent.exists():
        return parent / f"{repo_root.name}-merge-train-wt"
    return Path(tempfile.gettempdir()) / "fractalpus-merge-train-wt"


def _inner_astra_timeout(outer_timeout: int) -> int:
    if outer_timeout > 10:
        return outer_timeout - 5
    if outer_timeout > 1:
        return outer_timeout - 1
    return 1


def _build_default_astra_cmd(
    *,
    wt_path: Path,
    repo_root: Path,
    high_risk_files: Sequence[str],
    base: str,
    effort: str = _DEFAULT_ASTRA_EFFORT,
    meta_path: Path | None = None,
    out_path: Path | None = None,
    timeout: int = 300,
    prompt_override: str | None = None,
) -> str:
    # P0 F-01: ALWAYS invoke the trusted host repo_root script, never the untrusted wt_path copy.
    script = repo_root / "scripts" / "invoke_astra_portable.py"
    files_str = ", ".join(high_risk_files) if high_risk_files else "(all changed files)"
    prompt = prompt_override or (
        f"Audit high-risk merge train changes against {base} in files: {files_str}. "
        "Report any P0/P1 security, safety-rail, or orchestration regressions."
    )
    argv: list[str] = [
        sys.executable, "-B", str(script),
        "--mode", "audit",
        "--cwd", str(wt_path),
        "--policy-root", str(repo_root),
        "--effort", effort,
    ]
    if meta_path is not None:
        argv.extend(["--meta-json", str(meta_path)])
    if out_path is not None:
        argv.extend(["-o", str(out_path)])
    argv.extend([
        "--timeout", str(timeout),
        "--prompt", prompt,
    ])
    return _cmd_from_argv(argv)


def _extract_conflict_files(wt_path: Path) -> list[str]:
    proc = _run_git(["diff", "--name-only", "--diff-filter=U"], cwd=wt_path, check=False)
    if proc.returncode != 0:
        return []
    return sorted({_norm_rel(line.strip()) for line in proc.stdout.splitlines() if line.strip()})


def _cleanup_worktree_and_ref(repo_root: Path, wt_path: Path | None, ref_name: str | None) -> None:
    """Remove an ephemeral git worktree via `git worktree remove` and delete its ref."""
    if wt_path is not None:
        if wt_path.exists():
            proc = _run_git(["worktree", "remove", "--force", str(wt_path)], cwd=repo_root, check=False)
            if proc.returncode != 0:
                _run_git(["worktree", "prune"], cwd=repo_root, check=False)
                _run_git(["worktree", "remove", "--force", str(wt_path)], cwd=repo_root, check=False)
        else:
            _run_git(["worktree", "prune"], cwd=repo_root, check=False)
    if ref_name:
        full_ref = ref_name if ref_name.startswith("refs/") else f"refs/heads/{ref_name}"
        _run_git(["update-ref", "-d", full_ref], cwd=repo_root, check=False)


def _count_leaks(repo_root: Path, wt_prefix: str, ref_prefix: str) -> tuple[int, int]:
    """Count any remaining worktrees or refs belonging to this merge train run."""
    wt_proc = _run_git(["worktree", "list", "--porcelain"], cwd=repo_root, check=False)
    leaked_wt = 0
    if wt_proc.returncode == 0:
        norm_prefix = wt_prefix.replace("\\", "/").rstrip("/").lower()
        prefix_name = norm_prefix.rsplit("/", 1)[-1]
        for line in wt_proc.stdout.splitlines():
            if line.startswith("worktree "):
                wt_str = line[len("worktree "):].strip().replace("\\", "/").rstrip("/").lower()
                wt_name = wt_str.rsplit("/", 1)[-1]
                if wt_name == prefix_name or wt_name.startswith(f"{prefix_name}_"):
                    leaked_wt += 1

    ref_proc = _run_git(["for-each-ref", "--format=%(refname)", "refs/heads/_train/"], cwd=repo_root, check=False)
    leaked_refs = 0
    if ref_proc.returncode == 0:
        norm_ref_prefix = ref_prefix.strip().lstrip("/")
        if norm_ref_prefix.startswith("refs/heads/"):
            full_prefix = f"{norm_ref_prefix}_"
        else:
            full_prefix = f"refs/heads/{norm_ref_prefix}_"
        leaked_refs = len([
            ln for ln in ref_proc.stdout.splitlines()
            if ln.strip().startswith(full_prefix)
        ])
    return leaked_wt, leaked_refs


def evaluate_crosscheck_gate(
    crosscheck_result: dict[str, Any],
    *,
    policy: str = "advisory",
) -> tuple[bool, str | None]:
    """Evaluate a behavioral crosscheck result under the configured policy."""
    if policy == "advisory":
        return (True, None)
    verdict = crosscheck_result.get("verdict")
    if policy == "gate":
        if verdict != "no_interaction_in_probes":
            return (False, f"behavioral crosscheck failed under gate policy: verdict={verdict}")
        return (True, None)
    if policy == "gate_p0":
        if (
            crosscheck_result.get("p0_conflict") is True
            or crosscheck_result.get("interaction_detected") is True
        ):
            return (False, f"behavioral crosscheck failed under gate_p0 policy: verdict={verdict}")
        blocking_verdicts = {
            "interaction_detected",
            "interaction_found",
            "conflict",
            "p0_conflict",
            "failed",
            "error",
            "timeout",
        }
        if verdict in blocking_verdicts:
            return (False, f"behavioral crosscheck failed under gate_p0 policy: verdict={verdict}")
        allowed_verdicts = {
            "no_interaction_in_probes",
            "skipped",
            "no_probes",
            "inconclusive",
            "branch_already_broken",
        }
        if verdict in allowed_verdicts:
            return (True, None)
        return (False, f"behavioral crosscheck failed under gate_p0 policy: verdict={verdict}")
    return (False, "unknown_crosscheck_policy")


_ALLOWED_RANKING_FALLBACK_REASONS: frozenset[str] = frozenset({
    "single_branch_or_empty",
    "no_probes",
    "module_unavailable",
    "jev_unconfigured_offline",
    "jev_transport_unavailable",
    "jev_transport_error",
    "jev_transport_timeout",
    "jev_type_error",
    "ranking_fallback",
})
_SAFE_FALLBACK_REASON_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_FALLBACK_SECRET_MARKERS: tuple[str, ...] = ("key", "token", "secret", "bearer", "password")


def _sanitize_ranking_fallback_reason(
    reason: Any, *, default: str = "ranking_fallback"
) -> str | None:
    if reason is None:
        return None
    if isinstance(reason, str):
        cleaned = reason.strip()
        if not cleaned:
            return default
        if cleaned in _ALLOWED_RANKING_FALLBACK_REASONS:
            return cleaned
        lowered = cleaned.lower()
        if _SAFE_FALLBACK_REASON_RE.match(cleaned) and not any(
            marker in lowered for marker in _FALLBACK_SECRET_MARKERS
        ):
            return cleaned
    return default


def resolve_jev_live_config(config_path: Path | None = None) -> dict[str, Any]:
    """Resolve Jev live API configuration metadata without exposing secrets."""
    cfg_file = config_path if config_path is not None else (Path.home() / ".fractalpus" / "config.json")
    raw_cfg: dict[str, Any] = {}
    try:
        if cfg_file.is_file():
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw_cfg = loaded
    except Exception:
        raw_cfg = {}

    jev_section = raw_cfg.get("jev") if isinstance(raw_cfg.get("jev"), dict) else {}

    def _clean_str(val: Any) -> str | None:
        if isinstance(val, str):
            s = val.strip()
            return s if s else None
        return None

    endpoint = (
        _clean_str(jev_section.get("endpoint"))
        or _clean_str(jev_section.get("base_url"))
        or _clean_str(raw_cfg.get("endpoint"))
        or _clean_str(raw_cfg.get("base_url"))
    )
    model = _clean_str(jev_section.get("model")) or _clean_str(raw_cfg.get("model"))

    env_key = os.environ.get("JEV_API_KEY")
    if isinstance(env_key, str) and env_key.strip():
        return {
            "configured": True,
            "source": "env",
            "endpoint": endpoint,
            "model": model,
        }

    cfg_key = (
        _clean_str(jev_section.get("api_key"))
        or _clean_str(raw_cfg.get("JEV_API_KEY"))
        or _clean_str(raw_cfg.get("api_key"))
    )
    if cfg_key:
        return {
            "configured": True,
            "source": "config",
            "endpoint": endpoint,
            "model": model,
        }

    try:
        _jev = _load_sibling_module("jev_adapter", base_dir=Path(__file__).resolve().parent)
        if callable(getattr(_jev, "is_configured", None)) and _jev.is_configured():
            return {
                "configured": True,
                "source": "jev_adapter",
                "endpoint": endpoint,
                "model": model,
            }
    except Exception:
        pass

    return {
        "configured": False,
        "source": "none",
        "endpoint": endpoint,
        "model": model,
    }


def _append_routing_ledger_receipt(repo_root: Path, entry: dict[str, Any]) -> None:
    """Append a single JSONL routing telemetry receipt (strictly fail-open)."""
    try:
        ledger_path = repo_root / ".ops" / "routing_ledger.jsonl"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(entry, sort_keys=True) + "\n"
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(payload)
    except Exception:
        return


def _run_behavioral_crosscheck(
    *,
    base: str,
    branches: Sequence[str],
    test_cmd: str,
    crosscheck_cmd: str | None,
    crosscheck_policy: str,
    repo_root: Path,
    worktree_root: Path,
    timeout: int,
) -> dict[str, Any]:
    """Invoke behavioral_crosscheck across all branch pairs when at least two branches are evaluated."""
    t0 = time.monotonic()
    jev_cfg = resolve_jev_live_config()

    def _emit_ledger(out: dict[str, Any]) -> None:
        latency_ms = int((time.monotonic() - t0) * 1000)
        cc_passed, _ = evaluate_crosscheck_gate(out, policy=crosscheck_policy)
        _append_routing_ledger_receipt(
            repo_root,
            {
                "ts_utc": _utc_now_iso(),
                "subsystem": "merge_train_crosscheck",
                "policy": crosscheck_policy,
                "verdict": out.get("verdict"),
                "passed": cc_passed,
                "branch_count": len(branches),
                "pairs_checked": int(out.get("pairs_checked", 0)),
                "jev_live": bool(out.get("jev_live", False)),
                "ranking_mode": str(out.get("ranking_mode", "deterministic_fallback")),
                "ranking_fallback_reason": _sanitize_ranking_fallback_reason(
                    out.get("ranking_fallback_reason")
                ),
                "latency_ms": latency_ms,
            },
        )

    if len(branches) < 2:
        out: dict[str, Any] = {
            "enabled": True,
            "verdict": "no_interaction_in_probes",
            "policy": crosscheck_policy,
            "probes_coverage": {"total": 0, "executed": 0, "skipped": 0},
            "note": "single_branch_or_empty",
            "pairs_checked": 0,
            "checked_pairs": [],
            "pair_verdicts": [],
            "jev_live": False,
            "ranking_mode": "deterministic_fallback",
            "ranking_fallback_reason": "single_branch_or_empty",
        }
        _emit_ledger(out)
        return out

    probe_cmd = (crosscheck_cmd if crosscheck_cmd is not None else test_cmd) or ""
    if not probe_cmd.strip():
        out = {
            "enabled": True,
            "verdict": "no_probes",
            "inconclusive_reason": "empty crosscheck probe command",
            "policy": crosscheck_policy,
            "pairs_checked": 0,
            "checked_pairs": [],
            "pair_verdicts": [],
            "jev_live": False,
            "ranking_mode": "deterministic_fallback",
            "ranking_fallback_reason": "no_probes",
        }
        _emit_ledger(out)
        return out

    try:
        _bc = _load_sibling_module("behavioral_crosscheck", base_dir=Path(__file__).resolve().parent)
        ProbeSpec = _bc.ProbeSpec
        run_crosscheck = _bc.run_crosscheck
    except (ImportError, AttributeError):
        out = {
            "enabled": True,
            "verdict": "inconclusive_env_error",
            "inconclusive_reason": "behavioral_crosscheck module unavailable",
            "policy": crosscheck_policy,
            "passed": False,
            "pairs_checked": 0,
            "checked_pairs": [],
            "pair_verdicts": [],
            "jev_live": False,
            "ranking_mode": "deterministic_fallback",
            "ranking_fallback_reason": "module_unavailable",
        }
        _emit_ledger(out)
        return out

    probes = [
        ProbeSpec(
            probe_id="train_contract",
            contract="merge_train_probe",
            cmd=probe_cmd,
            timeout_s=timeout,
        )
    ]

    def _pair_severity_rank(pair_raw: dict[str, Any], pair_passed: bool) -> int:
        verdict = pair_raw.get("verdict")
        if (
            pair_raw.get("p0_conflict") is True
            or pair_raw.get("interaction_detected") is True
            or verdict in {"interaction_found", "interaction_detected", "conflict", "p0_conflict"}
        ):
            return 0
        if (
            not pair_passed
            or (isinstance(verdict, str) and verdict.startswith("inconclusive_"))
            or verdict in {"error", "timeout", "failed"}
        ):
            return 1
        if verdict in {"inconclusive", "branch_already_broken", "skipped", "no_probes"}:
            return 2
        if verdict == "no_interaction_in_probes":
            return 3
        return 2

    pairs = list(itertools.combinations(branches, 2))
    pair_verdicts: list[dict[str, Any]] = []
    best_rank: int | None = None
    best_raw: dict[str, Any] = {}

    for branch_a, branch_b in pairs:
        call_kwargs: dict[str, Any] = {
            "base": base,
            "branch_a": branch_a,
            "branch_b": branch_b,
            "probes": probes,
            "repo_root": repo_root,
            "worktree_root": worktree_root,
            "timeout_s": timeout,
        }
        pair_fallback_reason: str | None = None
        try:
            if jev_cfg["configured"]:
                try:
                    pair_res = run_crosscheck(**call_kwargs, jev_rank=True)
                except TypeError:
                    pair_fallback_reason = "jev_type_error"
                    pair_res = run_crosscheck(**call_kwargs)
                except TimeoutError:
                    pair_fallback_reason = "jev_transport_timeout"
                    pair_res = run_crosscheck(**call_kwargs)
                except (OSError, RuntimeError, ValueError):
                    pair_fallback_reason = "jev_transport_error"
                    pair_res = run_crosscheck(**call_kwargs)
            else:
                pair_fallback_reason = "jev_unconfigured_offline"
                pair_res = run_crosscheck(**call_kwargs)
        except Exception as exc:
            safe_err = (
                "jev_transport_timeout"
                if isinstance(exc, TimeoutError)
                else "jev_transport_error"
            )
            pair_verdicts.append(
                {
                    "branch_a": branch_a,
                    "branch_b": branch_b,
                    "verdict": "inconclusive_env_error",
                    "passed": False,
                    "jev_live": False,
                    "ranking_mode": "error",
                    "ranking_fallback_reason": safe_err,
                }
            )
            out = {
                "enabled": True,
                "verdict": "inconclusive_env_error",
                "inconclusive_reason": f"crosscheck invocation failed: {type(exc).__name__}",
                "policy": crosscheck_policy,
                "passed": False,
                "jev_live": False,
                "ranking_mode": "error",
                "ranking_fallback_reason": safe_err,
                "pairs_checked": len(pair_verdicts),
                "checked_pairs": [list(p) for p in pairs[: len(pair_verdicts)]],
                "pair_verdicts": pair_verdicts,
            }
            _emit_ledger(out)
            return out

        pair_raw = pair_res if isinstance(pair_res, dict) else {}
        if not jev_cfg["configured"]:
            pair_jev_live, pair_ranking_mode, pair_reason = (
                False,
                "deterministic_fallback",
                "jev_unconfigured_offline",
            )
        elif pair_fallback_reason is not None:
            pair_jev_live, pair_ranking_mode, pair_reason = (
                False,
                "deterministic_fallback",
                pair_fallback_reason,
            )
        elif pair_raw.get("ranking_source") == "jev_live":
            pair_jev_live, pair_ranking_mode, pair_reason = True, "jev_live", None
        else:
            raw_reason = pair_raw.get("ranking_fallback_reason")
            safe_reason = (
                "jev_transport_unavailable"
                if raw_reason is None or (isinstance(raw_reason, str) and not raw_reason.strip())
                else _sanitize_ranking_fallback_reason(raw_reason, default="ranking_fallback")
            )
            pair_jev_live, pair_ranking_mode, pair_reason = (
                False,
                "deterministic_fallback",
                safe_reason,
            )

        pair_passed, _ = evaluate_crosscheck_gate(pair_raw, policy=crosscheck_policy)
        pair_verdicts.append(
            {
                "branch_a": branch_a,
                "branch_b": branch_b,
                "verdict": pair_raw.get("verdict"),
                "passed": pair_passed,
                "jev_live": pair_jev_live,
                "ranking_mode": pair_ranking_mode,
                "ranking_fallback_reason": pair_reason,
            }
        )
        rank = _pair_severity_rank(pair_raw, pair_passed)
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_raw = pair_raw

    safe_keys = (
        "verdict",
        "probes_coverage",
        "p0_conflict",
        "interaction_detected",
        "inconclusive_reason",
        "note",
        "ranking_source",
    )
    out = {k: best_raw[k] for k in safe_keys if k in best_raw}
    all_live = all(pv["jev_live"] for pv in pair_verdicts)
    if all_live:
        agg_jev_live = True
        agg_ranking_mode = "jev_live"
        agg_reason: str | None = None
    else:
        agg_jev_live = False
        agg_ranking_mode = "deterministic_fallback"
        first_reason = next(
            (
                pv["ranking_fallback_reason"]
                for pv in pair_verdicts
                if pv["ranking_fallback_reason"] is not None
            ),
            None,
        )
        agg_reason = _sanitize_ranking_fallback_reason(
            first_reason, default="jev_transport_unavailable"
        )
        if agg_reason is None:
            agg_reason = "jev_transport_unavailable"

    out["enabled"] = True
    out["policy"] = crosscheck_policy
    out["checked_pairs"] = [list(p) for p in pairs]
    out["pairs_checked"] = len(pairs)
    out["pair_verdicts"] = pair_verdicts
    out["jev_live"] = agg_jev_live
    out["ranking_mode"] = agg_ranking_mode
    out["ranking_fallback_reason"] = _sanitize_ranking_fallback_reason(agg_reason)
    _emit_ledger(out)
    return out


def _iter_config_paths(repo_root: Path) -> list[Path]:
    return [
        repo_root / ".ops" / "fractalpus.json",
        repo_root / "fractalpus.config.json",
        Path.home() / ".config" / "fractalpus" / "config.json",
    ]


def _load_raw_json_config(path: Path) -> dict[str, Any]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _resolve_active_gear(repo_root: Path) -> tuple[str, int]:
    """Resolve active gear (name, rank) cleanly without raising KeyError."""
    gear_name: str | None = None
    gears_map: dict[str, Any] = {}
    gs_module: Any = None
    try:
        gs_module = _load_sibling_module("gear_shifting", base_dir=Path(__file__).resolve().parent)
    except Exception:
        gs_module = None

    try:
        config_loader = _load_sibling_module("config_loader", base_dir=Path(__file__).resolve().parent)
        cfg = config_loader.load_config(cwd=repo_root) if hasattr(config_loader, "load_config") else {}
        if isinstance(cfg, dict):
            if isinstance(cfg.get("gears"), dict):
                gears_map.update(cfg["gears"])
            gs = cfg.get("gear_state")
            if isinstance(gs, dict):
                active = gs.get("active_gear")
                if isinstance(active, str) and active.strip():
                    gear_name = active.strip().lower()
                elif gs_module is not None and hasattr(gs_module, "resolve_gear"):
                    resolved = gs_module.resolve_gear(cfg)
                    if isinstance(resolved, dict):
                        rg = resolved.get("gear")
                        if isinstance(rg, str) and rg.strip():
                            gear_name = rg.strip().lower()
                if not gear_name:
                    for key in ("active_gear", "default", "current"):
                        val = gs.get(key)
                        if isinstance(val, str) and val.strip():
                            gear_name = val.strip().lower()
                            break
    except Exception:
        pass

    if not gear_name:
        for cfg_path in _iter_config_paths(repo_root):
            raw = _load_raw_json_config(cfg_path)
            if not raw:
                continue
            if isinstance(raw.get("gears"), dict):
                for k, v in raw["gears"].items():
                    gears_map.setdefault(k, v)
            gs = raw.get("gear_state")
            if isinstance(gs, dict):
                for key in ("active_gear", "default", "current"):
                    val = gs.get(key)
                    if isinstance(val, str) and val.strip():
                        gear_name = val.strip().lower()
                        break
            if gear_name:
                break

    if not gear_name:
        return ("cruise", _DEFAULT_GEAR_RANKS["cruise"])

    # Determine rank safely.
    rank: int | None = None
    entry = gears_map.get(gear_name)
    if isinstance(entry, dict) and isinstance(entry.get("rank"), int) and not isinstance(entry.get("rank"), bool):
        rank = entry["rank"]
    if rank is None and gs_module is not None:
        default_ranks = getattr(gs_module, "DEFAULT_GEAR_RANKS", None)
        if isinstance(default_ranks, dict) and isinstance(default_ranks.get(gear_name), int):
            rank = default_ranks[gear_name]
    if rank is None and gear_name in _DEFAULT_GEAR_RANKS:
        rank = _DEFAULT_GEAR_RANKS[gear_name]
    if rank is None:
        custom_default = getattr(gs_module, "CUSTOM_GEAR_DEFAULT_RANK", 50) if gs_module is not None else 50
        rank = custom_default if isinstance(custom_default, int) else 50
    return (gear_name, rank)


def _resolve_astra_policy(
    repo_root: Path,
    astra_audit: bool,
    astra_policy: str | None,
) -> dict[str, Any]:
    gear_name, gear_rank = _resolve_active_gear(repo_root)
    auto_on = (gear_name in _AUTO_ON_GEARS) or (gear_rank >= 30)
    if astra_policy == "off":
        return {
            "enabled": False,
            "auto_on_gear": gear_name if auto_on else None,
            "policy": "off",
            "reason": "policy_off",
            "gear_name": gear_name,
            "gear_rank": gear_rank,
        }
    if astra_audit or auto_on:
        effective_policy = astra_policy if astra_policy is not None else ("gate" if auto_on else "warn")
        return {
            "enabled": True,
            "auto_on_gear": gear_name if auto_on else None,
            "policy": effective_policy,
            "reason": "auto_on_gear" if (auto_on and not astra_audit) else "explicit_flag",
            "gear_name": gear_name,
            "gear_rank": gear_rank,
        }
    return {
        "enabled": False,
        "auto_on_gear": None,
        "policy": astra_policy or "off",
        "reason": "gear_below_threshold" if astra_policy is not None else "disabled",
        "gear_name": gear_name,
        "gear_rank": gear_rank,
    }


def _default_astra_audit_result(
    *,
    enabled: bool = False,
    auto_on_gear: str | None = None,
    policy: str = "off",
    model: str = _DEFAULT_ASTRA_MODEL,
    effort: str = _DEFAULT_ASTRA_EFFORT,
    passes_used: int = 0,
    pass_cap: int = 1,
    dedup_key: str | None = None,
    exit_code: int | None = None,
    elapsed_s: float = 0.0,
    severity_counts: dict[str, int] | None = None,
    verdict: str = "skipped",
    would_block: bool = False,
    reason: str = "disabled",
    output_sha256: str | None = None,
    session_id: str | None = None,
    stubbed: bool = False,
) -> dict[str, Any]:
    counts = dict(severity_counts) if severity_counts is not None else {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
    return {
        "enabled": enabled,
        "auto_on_gear": auto_on_gear,
        "policy": policy,
        "model": model,
        "effort": effort,
        "passes_used": passes_used,
        "pass_cap": pass_cap,
        "dedup_key": dedup_key,
        "exit_code": exit_code,
        "elapsed_s": elapsed_s,
        "severity_counts": counts,
        "verdict": verdict,
        "would_block": would_block,
        "reason": reason,
        "output_sha256": output_sha256,
        "session_id": session_id,
        "stubbed": stubbed,
    }


def _resolve_jev_hook_flags(repo_root: Path, hook_names: Sequence[str]) -> dict[str, bool]:
    """Resolve jev.live_hooks flags from config_loader + raw JSON precedence fallback."""
    resolved: dict[str, bool] = {}
    enabled_seen = False
    used_merged_jev = False
    try:
        config_loader = _load_sibling_module("config_loader", base_dir=Path(__file__).resolve().parent)
        jev_cfg: Any = None
        if hasattr(config_loader, "resolve_jev_config"):
            jev_cfg = config_loader.resolve_jev_config(cwd=repo_root)
        else:
            cfg = config_loader.load_config(cwd=repo_root)
            if isinstance(cfg, dict) and isinstance(cfg.get("jev"), dict):
                jev_cfg = cfg["jev"]
        if isinstance(jev_cfg, dict) and jev_cfg:
            used_merged_jev = True
            if "enabled" in jev_cfg:
                enabled_seen = True
                if jev_cfg["enabled"] is not True:
                    return {name: False for name in hook_names}
            live_hooks = jev_cfg.get("live_hooks")
            if isinstance(live_hooks, dict):
                for name in hook_names:
                    if name in live_hooks:
                        resolved[name] = (live_hooks[name] is True)
    except Exception:
        pass

    if not used_merged_jev:
        # Fallback raw JSON files in precedence order (higher precedence wins, incl. explicit False).
        for cfg_path in _iter_config_paths(repo_root):
            if all(name in resolved for name in hook_names) and enabled_seen:
                break
            raw = _load_raw_json_config(cfg_path)
            jev_raw = raw.get("jev")
            if not isinstance(jev_raw, dict):
                continue
            if not enabled_seen and "enabled" in jev_raw:
                enabled_seen = True
                if jev_raw["enabled"] is not True:
                    return {name: False for name in hook_names}
            live_hooks = jev_raw.get("live_hooks")
            if isinstance(live_hooks, dict):
                for name in hook_names:
                    if name not in resolved and name in live_hooks:
                        resolved[name] = (live_hooks[name] is True)

    for name in hook_names:
        resolved.setdefault(name, False)
    return resolved


def _maybe_run_jev_pr_gate_advisory(
    *,
    repo_root: Path,
    base: str,
    branches: Sequence[str],
    high_risk_files: Sequence[str],
    risk_score: int,
    touched_files: Sequence[str] | None = None,
    diff_text: str = "",
    issue_contract: str = "",
    _attempted: list[bool] | None = None,
) -> dict[str, Any] | None:
    """Strictly fail-open (except TypeError), config-gated advisory Jev PR gate hook (W105-J)."""
    try:
        flags = _resolve_jev_hook_flags(repo_root, ("pr_risk", "merge_train_pr_gate"))
        if not (flags.get("pr_risk", False) or flags.get("merge_train_pr_gate", False)):
            return None

        jev_adapter = _load_sibling_module("jev_adapter", base_dir=Path(__file__).resolve().parent)

        if not hasattr(jev_adapter, "compute_judgment_cache_key"):
            return None
        if not jev_adapter.is_configured():
            return None

        jev_gates = _load_sibling_module("jev_gates", base_dir=Path(__file__).resolve().parent)

        files_arg = list(touched_files) if touched_files else list(high_risk_files)
        bounded_diff = (diff_text or "")[:8000]
        contract = issue_contract or (
            f"merge_train base={base} branches={','.join(branches)} risk_score={risk_score}"
        )
        if _attempted is not None:
            _attempted.append(True)
        return jev_gates.evaluate_pr_gate(
            files=files_arg,
            diff_text=bounded_diff,
            issue_contract=contract,
            live=True,
        )
    except TypeError:
        raise
    except Exception:
        return None


def _run_jev_pr_risk_prescreen(
    *,
    repo_root: Path,
    touched_files: Sequence[str],
    diff_text: str = "",
    issue_contract: str = "",
    existing_advisory: dict[str, Any] | None = None,
    skip_live_if_attempted: bool = False,
) -> dict[str, Any] | None:
    """System-1 Jev pr_risk pre-screen before System-2 Astra (fail-open to Astra)."""
    flags = _resolve_jev_hook_flags(repo_root, ("pr_risk", "merge_train_pr_gate"))
    if not (flags.get("pr_risk", False) or flags.get("merge_train_pr_gate", False)):
        return None
    if existing_advisory is not None:
        return existing_advisory
    if skip_live_if_attempted:
        return None
    try:
        jev_adapter = _load_sibling_module("jev_adapter", base_dir=Path(__file__).resolve().parent)
        if hasattr(jev_adapter, "is_configured") and not jev_adapter.is_configured():
            return {"status": "unavailable", "enabled": True, "reason": "unconfigured"}
        jev_gates = _load_sibling_module("jev_gates", base_dir=Path(__file__).resolve().parent)
        bounded_diff = (diff_text or "")[:8000]
        res = jev_gates.evaluate_pr_gate(
            files=list(touched_files),
            diff_text=bounded_diff,
            issue_contract=issue_contract,
            live=True,
        )
        return res if isinstance(res, dict) else {"status": "ok", "raw_result": res}
    except Exception as exc:
        return {"status": "unavailable", "enabled": True, "reason": str(exc) or type(exc).__name__}


_SEV_KV_RE = re.compile(r"\b(P[0-3])\s*[:=]\s*(\d+)\b", re.IGNORECASE)
_SEV_TAG_RE = re.compile(r"(?:\[(P[0-3])\]|\*\*(P[0-3])\*\*|Severity:\s*(P[0-3])\b)", re.IGNORECASE)
_FAIL_VERDICTS = frozenset({"fail", "failed", "blocked", "block", "error", "reject", "rejected"})
_CLEAN_VERDICTS = frozenset({"pass", "passed", "ok", "clean", "approve", "approved", "warn", "warning"})
_FAIL_STATUSES = frozenset({"fail", "failed", "error", "timeout", "blocked"})
_FAIL_TEXT_RE = re.compile(
    r"\b(?:verdict\s*[:=]\s*(?:fail|failed|blocked|block|error|reject|rejected)|status\s*[:=]\s*(?:fail|failed|error|timeout|blocked))\b",
    re.IGNORECASE,
)
_CLEAN_TEXT_RE = re.compile(
    r"\b(?:verdict\s*[:=]\s*pass|no\s+(?:P0/?P1\s+)?findings?|no\s+issues?\s+found|clean)\b",
    re.IGNORECASE,
)


def _parse_astra_output(raw_text: str, rc: int) -> dict[str, Any]:
    """Fail-closed parser for System-2 Astra audit output (F-09)."""
    zero_counts = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
    if rc == 124:
        return {"ok": False, "reason": "timeout", "severity_counts": zero_counts}
    if rc != 0:
        return {"ok": False, "reason": f"exit_{rc}", "severity_counts": zero_counts}

    stripped = (raw_text or "").strip()
    if not stripped:
        return {"ok": False, "reason": "empty_output", "severity_counts": zero_counts}

    counts = dict(zero_counts)
    session_id: str | None = None
    stubbed = False

    if stripped.startswith("{") or stripped.startswith("["):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            return {"ok": False, "reason": "unparseable_output", "severity_counts": zero_counts}
        if isinstance(data, dict):
            if isinstance(data.get("session_id"), str):
                session_id = data["session_id"]
            if isinstance(data.get("stubbed"), bool):
                stubbed = data["stubbed"]

            if "ok" in data:
                if not isinstance(data["ok"], bool):
                    return {"ok": False, "reason": "invalid_ok_field", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                if data["ok"] is False:
                    return {"ok": False, "reason": "explicit_ok:false", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}

            if "passed" in data:
                if not isinstance(data["passed"], bool):
                    return {"ok": False, "reason": "invalid_passed_field", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                if data["passed"] is False:
                    return {"ok": False, "reason": "explicit_passed:false", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}

            has_verdict = False
            if "verdict" in data and data["verdict"] is not None:
                if not isinstance(data["verdict"], str):
                    return {"ok": False, "reason": "invalid_verdict_field", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                v_norm = data["verdict"].strip().lower()
                if v_norm in _FAIL_VERDICTS:
                    return {"ok": False, "reason": f"explicit_verdict:{v_norm}", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                if v_norm not in _CLEAN_VERDICTS:
                    return {"ok": False, "reason": f"unrecognized_verdict:{v_norm}", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                has_verdict = True

            has_status = False
            if "status" in data and data["status"] is not None:
                if not isinstance(data["status"], str):
                    return {"ok": False, "reason": "invalid_status_field", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                s_norm = data["status"].strip().lower()
                if s_norm in _FAIL_STATUSES:
                    return {"ok": False, "reason": f"explicit_status:{s_norm}", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                has_status = True

            has_raw_counts = "severity_counts" in data or "counts" in data
            if has_raw_counts:
                raw_counts = data["severity_counts"] if "severity_counts" in data else data["counts"]
                if not isinstance(raw_counts, dict):
                    return {"ok": False, "reason": "invalid_severity_counts", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                seen_count_keys: set[str] = set()
                for k, val in raw_counts.items():
                    ku = str(k).upper()
                    if ku in counts:
                        if not (isinstance(val, int) and not isinstance(val, bool) and val >= 0):
                            return {"ok": False, "reason": "invalid_severity_counts", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                        if ku in seen_count_keys and counts[ku] != val:
                            return {"ok": False, "reason": "invalid_severity_counts", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                        counts[ku] = val
                        seen_count_keys.add(ku)

            has_findings = False
            finding_counts = dict(zero_counts)
            if "findings" in data and data["findings"] is not None:
                if not isinstance(data["findings"], list):
                    return {"ok": False, "reason": "invalid_findings", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                has_findings = True
                for item in data["findings"]:
                    if isinstance(item, dict):
                        sev = str(item.get("severity", "")).upper()
                        if sev in finding_counts:
                            finding_counts[sev] += 1

            if has_raw_counts and has_findings:
                for key in ("P0", "P1", "P2", "P3"):
                    if finding_counts[key] > counts[key]:
                        return {
                            "ok": False,
                            "reason": "contradictory_receipt",
                            "severity_counts": finding_counts,
                            "session_id": session_id,
                            "stubbed": stubbed,
                        }

            if has_raw_counts:
                return {
                    "ok": True,
                    "reason": "parsed_json",
                    "severity_counts": counts,
                    "session_id": session_id,
                    "stubbed": stubbed,
                }
            if has_findings:
                return {
                    "ok": True,
                    "reason": "parsed_json",
                    "severity_counts": finding_counts,
                    "session_id": session_id,
                    "stubbed": stubbed,
                }
            if has_verdict or has_status:
                return {
                    "ok": True,
                    "reason": "parsed_json",
                    "severity_counts": counts,
                    "session_id": session_id,
                    "stubbed": stubbed,
                }
            return {"ok": False, "reason": "unparseable_output", "severity_counts": zero_counts}
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    sev = str(item.get("severity", "")).upper()
                    if sev in counts:
                        counts[sev] += 1
            return {
                "ok": True,
                "reason": "parsed_json",
                "severity_counts": counts,
                "session_id": session_id,
                "stubbed": stubbed,
            }
        return {"ok": False, "reason": "unparseable_output", "severity_counts": zero_counts}

    if _FAIL_TEXT_RE.search(stripped):
        return {"ok": False, "reason": "explicit_text_failure", "severity_counts": zero_counts, "session_id": None, "stubbed": False}

    kv_matches = _SEV_KV_RE.findall(stripped)
    if kv_matches:
        for sev, num in kv_matches:
            counts[sev.upper()] = int(num)
        return {"ok": True, "reason": "parsed_text", "severity_counts": counts, "session_id": None, "stubbed": False}

    tag_matches = _SEV_TAG_RE.findall(stripped)
    if tag_matches:
        for grp in tag_matches:
            sev = next((g for g in grp if g), "")
            if sev and sev.upper() in counts:
                counts[sev.upper()] += 1
        return {"ok": True, "reason": "parsed_text", "severity_counts": counts, "session_id": None, "stubbed": False}

    if _CLEAN_TEXT_RE.search(stripped):
        return {"ok": True, "reason": "parsed_text", "severity_counts": counts, "session_id": None, "stubbed": False}

    return {"ok": False, "reason": "unparseable_output", "severity_counts": zero_counts}


def _evaluate_subset(
    *,
    repo_root: Path,
    worktree_root: Path,
    run_id: str,
    step_idx: int,
    base: str,
    base_sha: str,
    branches: Sequence[str],
    test_cmd: str,
    dry_run: bool,
    risk_gate: bool,
    astra_cmd: str,
    risk_threshold: int,
    timeout: int,
    created_refs: set[str],
    created_wts: set[Path],
    crosscheck: bool = False,
    crosscheck_policy: str = "advisory",
    crosscheck_cmd: str | None = None,
    astra_cfg: dict[str, Any] | None = None,
    branch_shas: dict[str, str] | None = None,
    astra_dedup_cache: dict[Any, dict[str, Any]] | None = None,
    auto_select_tests: bool = False,
    enforce_immutable_rails: bool = False,
    labels: Sequence[str] = (),
) -> EvalResult:
    suffix = "batch" if step_idx == 0 else f"b{step_idx}"
    ref_name = f"_train/{run_id}_{suffix}"
    wt_path = worktree_root / f"_train_{run_id}_{suffix}"
    worktree_root.mkdir(parents=True, exist_ok=True)
    created_refs.add(ref_name)
    created_wts.add(wt_path)

    effective_astra = astra_cfg or {
        "enabled": False,
        "auto_on_gear": None,
        "policy": "off",
        "reason": "disabled",
    }

    result = EvalResult(
        passed=False,
        ref_name=ref_name,
        worktree_path=str(wt_path),
        risk_gate_result={
            "triggered": False,
            "reason": "dry_run" if dry_run else ("disabled" if not risk_gate else "below_threshold"),
            "command": None,
            "returncode": None,
            "stdout_tail": "",
            "stderr_tail": "",
        },
        crosscheck_result={
            "enabled": False,
            "verdict": "skipped",
            "policy": crosscheck_policy,
        },
        astra_audit_result=_default_astra_audit_result(
            enabled=bool(effective_astra.get("enabled", False)),
            auto_on_gear=effective_astra.get("auto_on_gear"),
            policy=str(effective_astra.get("policy", "off")),
            verdict="skipped",
            reason="dry_run" if dry_run else str(effective_astra.get("reason", "disabled")),
        ),
        jev_pr_risk_result=None,
    )

    try:
        _run_git(["worktree", "add", "-B", ref_name, str(wt_path), base_sha], cwd=repo_root, check=True)

        # 1. Optimistic sequential merge of branches onto ephemeral ref.
        for br in branches:
            merge_proc = _run_git(
                [*_GIT_IDENTITY_ARGS, "merge", "--no-ff", "--no-edit", br],
                cwd=wt_path,
                check=False,
            )
            if merge_proc.returncode != 0:
                conflicts = _extract_conflict_files(wt_path)
                result.failure_stage = "merge_conflict"
                result.conflict_files = conflicts
                detail = ", ".join(conflicts) if conflicts else (merge_proc.stderr or merge_proc.stdout).strip()
                result.error_summary = f"merge conflict while merging '{br}': {detail}"
                _run_git(["merge", "--abort"], cwd=wt_path, check=False)
                return result

        # 2. Compute touched files & risk score using trusted operator repo_root policy.
        changed = _get_changed_files_status(wt_path, base_sha)
        touched_files = [rel for _, rel in changed]
        configured_globs = _resolve_configured_high_risk_globs(repo_root)
        risk_score, high_risk_files = assess_risk(
            touched_files,
            high_risk_globs=configured_globs,
            repo_root=wt_path,
        )
        result.risk_score = risk_score
        result.high_risk_files = high_risk_files

        # 2b. Fail-closed immutable rails check on diff & (for autonomous RSI PRs) touched/deleted paths.
        diff_proc = _run_git(["diff", "--no-color", base_sha, "HEAD"], cwd=wt_path, check=False)
        diff_text = diff_proc.stdout if diff_proc.returncode == 0 else ""
        ir_ok, ir_violations = _check_pr_immutable_rails(
            changed_files=changed,
            diff_text=diff_text,
            branches=branches,
            labels=labels,
            enforce_immutable_rails=enforce_immutable_rails,
            repo_root=wt_path,
        )
        if not ir_ok:
            result.failure_stage = "immutable_rail"
            result.immutable_rail_violations = ir_violations
            first = ir_violations[0] if ir_violations else {}
            result.error_summary = (
                f"immutable rail violation ({first.get('violation_code', 'NC-RAIL')}): "
                f"{first.get('target', '')} - {first.get('reason', 'blocked')}"
            )
            return result

        # 3. Semantic AST public-symbol & CLI-parser drift validator.
        ast_findings = validate_ast_drift(wt_path, base_sha)
        result.ast_findings = ast_findings
        if ast_findings:
            result.failure_stage = "ast_drift"
            first = ast_findings[0]
            result.error_summary = (
                f"{len(ast_findings)} AST drift finding(s); first: "
                f"{first['file']}:{first['symbol']} ({first['kind']})"
            )
            return result

        if dry_run:
            result.passed = True
            return result

        # 4. Execute verification command inside the ephemeral worktree (F-16: tests run before risk_gate/audits).
        effective_cmd = test_cmd
        if auto_select_tests:
            default_raw = _resolve_repo_default_test_cmd_raw(repo_root)
            effective_cmd = _resolve_impacted_test_cmd(wt_path, repo_root, touched_files, default_raw)
        if effective_cmd:
            rc, out_t, err_t = _run_shell_cmd(
                effective_cmd,
                cwd=wt_path,
                timeout=timeout,
                stream_output=True,
            )
            result.test_returncode = rc
            result.test_stdout_tail = out_t
            result.test_stderr_tail = err_t
            if rc != 0:
                result.failure_stage = "test"
                result.error_summary = f"test command exited with code {rc}"
                return result

        # 5. Run optional Jev advisory ONCE after tests pass (F-16), reusing computed diff_text.
        jev_advisory_attempted: list[bool] = []
        jev_advisory = _maybe_run_jev_pr_gate_advisory(
            repo_root=repo_root,
            base=base,
            branches=branches,
            high_risk_files=high_risk_files,
            risk_score=risk_score,
            touched_files=touched_files,
            diff_text=diff_text,
            _attempted=jev_advisory_attempted,
        )
        if jev_advisory is not None:
            result.risk_gate_result["jev_advisory"] = jev_advisory

        # 6. Optional behavioral crosscheck between merged branches.
        if crosscheck:
            cc_result = _run_behavioral_crosscheck(
                base=base,
                branches=branches,
                test_cmd=test_cmd,
                crosscheck_cmd=crosscheck_cmd,
                crosscheck_policy=crosscheck_policy,
                repo_root=repo_root,
                worktree_root=worktree_root,
                timeout=timeout,
            )
            result.crosscheck_result = cc_result
            cc_passed, cc_reason = evaluate_crosscheck_gate(cc_result, policy=crosscheck_policy)
            if not cc_passed:
                result.failure_stage = "behavioral_crosscheck"
                result.error_summary = cc_reason or "behavioral crosscheck failed"
                return result

        # 7. Uncorrelated dual-family adversarial risk gate (strictly after test_cmd & crosscheck pass).
        rg_reusable: dict[str, Any] | None = None
        if risk_gate and risk_score >= risk_threshold:
            if not astra_cmd:
                result.risk_gate_result = {
                    "triggered": False,
                    "verdict": "skipped",
                    "would_block": False,
                    "reason": "external_llm_unavailable",
                    "command": None,
                    "returncode": None,
                    "stdout_tail": "",
                    "stderr_tail": "",
                }
                if jev_advisory is not None:
                    result.risk_gate_result["jev_advisory"] = jev_advisory
            else:
                print(
                    f"[merge_train] risk_gate triggered (score={risk_score}): "
                    f"high_risk_files={high_risk_files}",
                    file=sys.stderr,
                    flush=True,
                )
                rg_t0 = time.monotonic()
                rg_session_id: str | None = None
                rg_model_used = _DEFAULT_ASTRA_MODEL
                rg_effort_used = _DEFAULT_ASTRA_EFFORT
                rg_meta_stubbed = False
                rg_output_text = ""
                with tempfile.TemporaryDirectory(prefix="astra_risk_gate_") as tmp_dir:
                    meta_path = Path(tmp_dir) / "astra_meta.json"
                    out_path = Path(tmp_dir) / "astra_out.txt"
                    cmd = astra_cmd
                    rc, stdout_full, stderr_full = _run_cmd_with_pg_kill(
                        cmd,
                        cwd=wt_path,
                        timeout=timeout,
                        extra_env={
                            "MERGE_TRAIN_HIGH_RISK_FILES": ",".join(high_risk_files),
                            "MERGE_TRAIN_RISK_SCORE": str(risk_score),
                            "MERGE_TRAIN_BASE": base,
                        },
                        shell=False,
                        tail_output=False,
                    )
                    rg_elapsed_s = round(time.monotonic() - rg_t0, 3)
                    if out_path.is_file():
                        try:
                            file_text = out_path.read_text(encoding="utf-8", errors="replace")
                            if file_text.strip():
                                rg_output_text = file_text
                        except OSError:
                            pass
                    if not rg_output_text:
                        rg_output_text = stdout_full or ""
                    if meta_path.is_file():
                        try:
                            meta = json.loads(meta_path.read_text(encoding="utf-8"))
                            if isinstance(meta, dict):
                                if isinstance(meta.get("session_id"), str):
                                    rg_session_id = meta["session_id"]
                                if isinstance(meta.get("model"), str):
                                    rg_model_used = meta["model"]
                                if isinstance(meta.get("effort"), str):
                                    rg_effort_used = meta["effort"]
                                if isinstance(meta.get("stubbed"), bool):
                                    rg_meta_stubbed = meta["stubbed"]
                        except Exception:
                            pass

                rg_parsed = _parse_astra_output(rg_output_text, rc)
                rg_counts = rg_parsed["severity_counts"]
                if rg_session_id is None and isinstance(rg_parsed.get("session_id"), str):
                    rg_session_id = rg_parsed["session_id"]
                rg_stubbed = bool(astra_cmd) or bool(rg_meta_stubbed) or bool(rg_parsed.get("stubbed"))
                result.risk_gate_result = {
                    "triggered": True,
                    "reason": "risk_threshold_exceeded",
                    "command": cmd,
                    "returncode": rc,
                    "stdout_tail": _tail(stdout_full),
                    "stderr_tail": _tail(stderr_full),
                    "severity_counts": rg_counts,
                    "session_id": rg_session_id,
                    "model": rg_model_used,
                    "effort": rg_effort_used,
                    "stubbed": rg_stubbed,
                }
                if jev_advisory is not None:
                    result.risk_gate_result["jev_advisory"] = jev_advisory
                if rc != 0:
                    result.failure_stage = "risk_gate"
                    result.error_summary = (
                        f"risk gate failed (rc={rc}) for high-risk files: {', '.join(high_risk_files)}"
                    )
                    return result
                if not rg_output_text.strip():
                    result.failure_stage = "risk_gate"
                    result.risk_gate_result["reason"] = "empty_output"
                    result.error_summary = (
                        f"risk gate failed (empty stdout) for high-risk files: {', '.join(high_risk_files)}"
                    )
                    return result
                if not rg_parsed["ok"]:
                    result.failure_stage = "risk_gate"
                    result.risk_gate_result["reason"] = str(rg_parsed["reason"])
                    result.error_summary = (
                        f"risk gate failed ({rg_parsed['reason']}) for high-risk files: {', '.join(high_risk_files)}"
                    )
                    return result
                if rg_counts["P0"] > 0 or rg_counts["P1"] > 0:
                    reason_str = f"blocking_findings:P0={rg_counts['P0']},P1={rg_counts['P1']}"
                    result.failure_stage = "risk_gate"
                    result.risk_gate_result["reason"] = reason_str
                    result.error_summary = (
                        f"risk gate failed ({reason_str}) for high-risk files: {', '.join(high_risk_files)}"
                    )
                    return result
                rg_reusable = {
                    "rc": rc,
                    "output_text": rg_output_text,
                    "elapsed_s": rg_elapsed_s,
                    "session_id": rg_session_id,
                    "model_used": rg_model_used,
                    "effort_used": rg_effort_used,
                    "stubbed": rg_stubbed,
                    "parsed": rg_parsed,
                }

        # 8. System-1 Jev pr_risk -> System-2 Astra audit (F-16: runs AFTER test_cmd & crosscheck pass).
        if effective_astra.get("enabled"):
            eff_policy = str(effective_astra.get("policy", "warn"))
            auto_on_gear = effective_astra.get("auto_on_gear")
            sha_map = branch_shas or {}
            subset_keys = [(br, sha_map.get(br, "")) for br in branches]
            subset_cache_key = tuple(sorted(subset_keys))
            dedup_key = ",".join(f"{br}@{sha[:12] if sha else 'unknown'}" for br, sha in subset_keys)

            cached_entry: dict[str, Any] | None = None
            if astra_dedup_cache is not None and subset_cache_key:
                if subset_cache_key in astra_dedup_cache:
                    cached_entry = dict(astra_dedup_cache[subset_cache_key])

            if cached_entry is not None:
                cached = cached_entry
                cached_jev = cached.pop("_jev_pr_risk_result", None)
                if cached_jev is not None:
                    result.jev_pr_risk_result = cached_jev
                elif jev_advisory is not None:
                    result.jev_pr_risk_result = jev_advisory
                cached["passes_used"] = 0
                cached["reason"] = "dedup_hit"
                cached["dedup_key"] = dedup_key
                cached["policy"] = eff_policy
                result.astra_audit_result = cached
                if eff_policy == "gate" and cached.get("verdict") in ("blocked", "error"):
                    result.failure_stage = "astra_audit"
                    result.error_summary = f"astra audit {cached.get('verdict')} (dedup_hit)"
                    return result
            elif not astra_cmd and rg_reusable is None:
                result.jev_pr_risk_result = _run_jev_pr_risk_prescreen(
                    repo_root=repo_root,
                    touched_files=touched_files,
                    diff_text=diff_text,
                    issue_contract=f"merge_train base={base} branches={','.join(branches)} risk_score={risk_score}",
                    existing_advisory=jev_advisory,
                    skip_live_if_attempted=bool(jev_advisory_attempted),
                )
                audit_rec = _default_astra_audit_result(
                    enabled=True,
                    auto_on_gear=auto_on_gear,
                    policy=eff_policy,
                    passes_used=0,
                    pass_cap=1,
                    dedup_key=dedup_key,
                    verdict="skipped",
                    would_block=False,
                    reason="external_llm_unavailable",
                )
                result.astra_audit_result = audit_rec
                if astra_dedup_cache is not None and subset_cache_key:
                    cached_store = dict(audit_rec)
                    if result.jev_pr_risk_result is not None:
                        cached_store["_jev_pr_risk_result"] = result.jev_pr_risk_result
                    astra_dedup_cache[subset_cache_key] = cached_store
            else:
                result.jev_pr_risk_result = _run_jev_pr_risk_prescreen(
                    repo_root=repo_root,
                    touched_files=touched_files,
                    diff_text=diff_text,
                    issue_contract=f"merge_train base={base} branches={','.join(branches)} risk_score={risk_score}",
                    existing_advisory=jev_advisory,
                    skip_live_if_attempted=bool(jev_advisory_attempted),
                )

                if rg_reusable is not None:
                    rc = int(rg_reusable["rc"])
                    output_text = str(rg_reusable["output_text"])
                    elapsed_s = float(rg_reusable["elapsed_s"])
                    session_id = rg_reusable["session_id"]
                    model_used = str(rg_reusable["model_used"])
                    effort_used = str(rg_reusable["effort_used"])
                    stubbed = bool(rg_reusable["stubbed"])
                    parsed = rg_reusable["parsed"]
                else:
                    jev_ctx_status = ""
                    jev_ctx_json = ""
                    if isinstance(result.jev_pr_risk_result, dict):
                        jev_ctx_status = str(
                            result.jev_pr_risk_result.get("jev_status")
                            or result.jev_pr_risk_result.get("status")
                            or result.jev_pr_risk_result.get("verdict")
                            or "present"
                        )
                        try:
                            jev_ctx_json = json.dumps(result.jev_pr_risk_result, sort_keys=True)[:2000]
                        except Exception:
                            jev_ctx_json = ""

                    t0 = time.monotonic()
                    session_id = None
                    model_used = _DEFAULT_ASTRA_MODEL
                    effort_used = _DEFAULT_ASTRA_EFFORT
                    meta_stubbed = False
                    output_text = ""

                    with tempfile.TemporaryDirectory(prefix="astra_audit_") as tmp_dir:
                        meta_path = Path(tmp_dir) / "astra_meta.json"
                        out_path = Path(tmp_dir) / "astra_out.txt"
                        audit_cmd = astra_cmd
                        extra_env = {
                            "MERGE_TRAIN_HIGH_RISK_FILES": ",".join(high_risk_files),
                            "MERGE_TRAIN_RISK_SCORE": str(risk_score),
                            "MERGE_TRAIN_BASE": base,
                        }
                        if jev_ctx_status:
                            extra_env["MERGE_TRAIN_JEV_PR_RISK_STATUS"] = jev_ctx_status
                        if jev_ctx_json:
                            extra_env["MERGE_TRAIN_JEV_PR_RISK_JSON"] = jev_ctx_json
                        rc, stdout_full, _stderr_full = _run_cmd_with_pg_kill(
                            audit_cmd,
                            cwd=wt_path,
                            timeout=timeout,
                            extra_env=extra_env,
                            shell=False,
                            tail_output=False,
                        )
                        elapsed_s = round(time.monotonic() - t0, 3)

                        if out_path.is_file():
                            try:
                                file_text = out_path.read_text(encoding="utf-8", errors="replace")
                                if file_text.strip():
                                    output_text = file_text
                            except OSError:
                                pass
                        if not output_text:
                            output_text = stdout_full or ""

                        if meta_path.is_file():
                            try:
                                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                                if isinstance(meta, dict):
                                    if isinstance(meta.get("session_id"), str):
                                        session_id = meta["session_id"]
                                    if isinstance(meta.get("model"), str):
                                        model_used = meta["model"]
                                    if isinstance(meta.get("effort"), str):
                                        effort_used = meta["effort"]
                                    if isinstance(meta.get("stubbed"), bool):
                                        meta_stubbed = meta["stubbed"]
                            except Exception:
                                pass

                    parsed = _parse_astra_output(output_text, rc)
                    if session_id is None and isinstance(parsed.get("session_id"), str):
                        session_id = parsed["session_id"]
                    stubbed = bool(astra_cmd) or bool(meta_stubbed) or bool(parsed.get("stubbed"))

                output_sha256 = (
                    hashlib.sha256(output_text.encode("utf-8", errors="replace")).hexdigest()
                    if output_text
                    else None
                )
                counts = parsed["severity_counts"]

                has_blocking = counts["P0"] > 0 or counts["P1"] > 0
                if not parsed["ok"]:
                    raw_reason = str(parsed["reason"])
                    if eff_policy == "gate":
                        verdict = "error"
                        would_block = True
                    else:
                        verdict = "warn"
                        would_block = True
                elif has_blocking:
                    raw_reason = f"blocking_findings:P0={counts['P0']},P1={counts['P1']}"
                    if eff_policy == "gate":
                        verdict = "blocked"
                        would_block = True
                    else:
                        verdict = "warn"
                        would_block = True
                else:
                    raw_reason = "clean"
                    verdict = "pass"
                    would_block = False

                audit_rec = _default_astra_audit_result(
                    enabled=True,
                    auto_on_gear=auto_on_gear,
                    policy=eff_policy,
                    model=model_used,
                    effort=effort_used,
                    passes_used=1,
                    pass_cap=1,
                    dedup_key=dedup_key,
                    exit_code=rc,
                    elapsed_s=elapsed_s,
                    severity_counts=counts,
                    verdict=verdict,
                    would_block=would_block,
                    reason=raw_reason,
                    output_sha256=output_sha256,
                    session_id=session_id,
                    stubbed=stubbed,
                )
                result.astra_audit_result = audit_rec
                if astra_dedup_cache is not None and subset_cache_key:
                    cached_store = dict(audit_rec)
                    if result.jev_pr_risk_result is not None:
                        cached_store["_jev_pr_risk_result"] = result.jev_pr_risk_result
                    astra_dedup_cache[subset_cache_key] = cached_store

                if eff_policy == "gate" and verdict in ("blocked", "error"):
                    result.failure_stage = "astra_audit"
                    result.error_summary = f"astra audit {verdict} ({raw_reason})"
                    return result

        result.passed = True
        return result
    finally:
        _cleanup_worktree_and_ref(repo_root, wt_path, ref_name)


def _bisect_culprits(
    branches: list[str],
    eval_fn: Callable[[list[str]], EvalResult],
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    """Isolate culprit branches via binary bisect, including 2-branch interaction failures."""
    cache: dict[tuple[str, ...], EvalResult] = {}
    trace: list[dict[str, Any]] = []

    def check(subset: list[str]) -> bool:
        key = tuple(subset)
        if key in cache:
            return cache[key].passed
        res = eval_fn(subset)
        cache[key] = res
        trace.append({
            "branches": list(subset),
            "status": "pass" if res.passed else "fail",
            "failure_stage": res.failure_stage,
        })
        return res.passed

    def narrow_side(target: list[str], fixed: list[str]) -> list[str]:
        """Return minimal subset of `target` that still fails when merged with `fixed`."""
        if len(target) <= 1:
            return list(target)
        mid = len(target) // 2
        left, right = target[:mid], target[mid:]
        if not check(left + fixed):
            return narrow_side(left, fixed)
        if not check(right + fixed):
            return narrow_side(right, fixed)
        # Need elements from both halves of target to trigger failure with fixed.
        min_l = narrow_side(left, right + fixed)
        min_r = narrow_side(right, min_l + fixed)
        return min_l + min_r

    def isolate(subset: list[str], known_failed: bool) -> list[str]:
        if not subset:
            return []
        if not known_failed and check(subset):
            return []
        if len(subset) == 1:
            return list(subset)
        mid = len(subset) // 2
        left, right = subset[:mid], subset[mid:]
        left_ok = check(left)
        right_ok = check(right)
        culprits: list[str] = []
        if not left_ok:
            culprits.extend(isolate(left, True))
        if not right_ok:
            culprits.extend(isolate(right, True))
        if left_ok and right_ok:
            # Cross-branch interaction (e.g. merge conflict or cross-glob AST break).
            min_l = narrow_side(left, right)
            min_r = narrow_side(right, min_l)
            culprits.extend(min_l + min_r)
        return culprits

    culprit_set = set(isolate(branches, True))
    # Re-verify remaining clean branches to catch co-occurring solo + cross-half interactions.
    while True:
        remaining = [b for b in branches if b not in culprit_set]
        if not remaining or check(remaining):
            break
        newly_isolated = isolate(remaining, True)
        if not newly_isolated:
            break
        prev_size = len(culprit_set)
        culprit_set.update(newly_isolated)
        if len(culprit_set) == prev_size:
            break
    culprits = [b for b in branches if b in culprit_set]
    clean = [b for b in branches if b not in culprit_set]
    return culprits, clean, trace


def _write_receipt_atomic(path: Path, receipt: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(receipt, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def run_merge_train(
    *,
    branches: Sequence[str],
    base: str = "main",
    test_cmd: str | None = None,
    dry_run: bool = False,
    risk_gate: bool = False,
    astra_cmd: str = "",
    risk_threshold: int = 1,
    worktree_root: Path | None = None,
    repo_root: Path | None = None,
    timeout: int = 300,
    crosscheck: bool | None = None,
    crosscheck_policy: str | None = None,
    crosscheck_cmd: str | None = None,
    astra_audit: bool = False,
    astra_policy: str | None = None,
    enforce_immutable_rails: bool = False,
    labels: Sequence[str] = (),
) -> dict[str, Any]:
    """Execute the optimistic merge train and return a graveyard-ready receipt dict."""
    ts_utc = _utc_now_iso()
    branch_list = [b.strip() for b in branches if b.strip()]
    base_ref = base.strip() or "main"

    if not branch_list:
        raise ValueError("At least one branch must be supplied via --branches.")

    effective_crosscheck = (len(branch_list) >= 2) if crosscheck is None else bool(crosscheck)
    effective_crosscheck_policy = (
        ("gate_p0" if len(branch_list) >= 2 else "advisory")
        if crosscheck_policy is None
        else crosscheck_policy
    )

    raw_root = (repo_root or Path.cwd()).resolve()
    top_proc = _run_git(["rev-parse", "--show-toplevel"], cwd=raw_root, check=False)
    resolved_repo = Path(top_proc.stdout.strip()).resolve() if top_proc.returncode == 0 else raw_root
    wt_root = (worktree_root.resolve() if worktree_root is not None else _default_worktree_root(resolved_repo))
    effective_test_cmd = _resolve_repo_default_test_cmd(resolved_repo) if test_cmd is None else test_cmd

    astra_cfg = _resolve_astra_policy(resolved_repo, astra_audit, astra_policy)
    astra_dedup_cache: dict[Any, dict[str, Any]] = {}

    run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{os.getpid()}_{secrets.token_hex(3)}"
    created_refs: set[str] = set()
    created_wts: set[Path] = set()
    wt_prefix = f"_train_{run_id}"
    ref_prefix = f"_train/{run_id}"
    step_counter = [0]

    receipt: dict[str, Any] = {
        "status": "fail",
        "base": base_ref,
        "branches": branch_list,
        "culprit_branches": [],
        "clean_branches": [],
        "failure_stage": None,
        "ast_findings": [],
        "conflict_files": [],
        "risk_score": 0,
        "high_risk_files": [],
        "immutable_rail_violations": [],
        "risk_gate_result": {
            "triggered": False,
            "reason": "not_run",
            "command": None,
            "returncode": None,
            "stdout_tail": "",
            "stderr_tail": "",
        },
        "crosscheck_result": {
            "enabled": False,
            "verdict": "skipped",
            "policy": effective_crosscheck_policy,
        },
        "astra_audit_result": _default_astra_audit_result(
            enabled=bool(astra_cfg.get("enabled", False)),
            auto_on_gear=astra_cfg.get("auto_on_gear"),
            policy=str(astra_cfg.get("policy", "off")),
            verdict="skipped",
            reason="dry_run" if dry_run else str(astra_cfg.get("reason", "disabled")),
        ),
        "jev_pr_risk_result": None,
        "test_returncode": None,
        "test_stdout_tail": "",
        "test_stderr_tail": "",
        "error_summary": "",
        "leaked_worktrees": 0,
        "leaked_refs": 0,
        "bisect_steps": 0,
        "bisect_trace": [],
        "timestamp_utc": ts_utc,
    }

    try:
        # Resolve base and all branch refs upfront before creating any worktree.
        base_proc = _run_git(["rev-parse", "--verify", f"{base_ref}^{{commit}}"], cwd=resolved_repo, check=False)
        if base_proc.returncode != 0:
            receipt["failure_stage"] = "resolve_refs"
            receipt["error_summary"] = f"base ref '{base_ref}' does not resolve to a commit"
            return receipt
        base_sha = base_proc.stdout.strip()

        missing_branches: list[str] = []
        branch_shas: dict[str, str] = {}
        for br in branch_list:
            proc = _run_git(["rev-parse", "--verify", f"{br}^{{commit}}"], cwd=resolved_repo, check=False)
            if proc.returncode != 0:
                missing_branches.append(br)
            else:
                branch_shas[br] = proc.stdout.strip()
        if missing_branches:
            receipt["failure_stage"] = "resolve_refs"
            receipt["culprit_branches"] = missing_branches
            receipt["clean_branches"] = [b for b in branch_list if b not in missing_branches]
            receipt["error_summary"] = f"branch ref(s) failed to resolve: {', '.join(missing_branches)}"
            return receipt

        def eval_subset(subset: Sequence[str]) -> EvalResult:
            idx = step_counter[0]
            step_counter[0] += 1
            return _evaluate_subset(
                repo_root=resolved_repo,
                worktree_root=wt_root,
                run_id=run_id,
                step_idx=idx,
                base=base_ref,
                base_sha=base_sha,
                branches=subset,
                test_cmd=effective_test_cmd,
                dry_run=dry_run,
                risk_gate=risk_gate,
                astra_cmd=astra_cmd,
                risk_threshold=risk_threshold,
                timeout=timeout,
                created_refs=created_refs,
                created_wts=created_wts,
                crosscheck=effective_crosscheck,
                crosscheck_policy=effective_crosscheck_policy,
                crosscheck_cmd=crosscheck_cmd,
                astra_cfg=astra_cfg,
                branch_shas=branch_shas,
                astra_dedup_cache=astra_dedup_cache,
                auto_select_tests=(test_cmd is None),
                enforce_immutable_rails=enforce_immutable_rails,
                labels=labels,
            )

        batch_res = eval_subset(branch_list)
        receipt["ast_findings"] = batch_res.ast_findings
        receipt["conflict_files"] = batch_res.conflict_files
        receipt["risk_score"] = batch_res.risk_score
        receipt["high_risk_files"] = batch_res.high_risk_files
        receipt["immutable_rail_violations"] = batch_res.immutable_rail_violations
        receipt["risk_gate_result"] = batch_res.risk_gate_result
        receipt["crosscheck_result"] = batch_res.crosscheck_result
        receipt["astra_audit_result"] = batch_res.astra_audit_result
        receipt["jev_pr_risk_result"] = batch_res.jev_pr_risk_result
        receipt["test_returncode"] = batch_res.test_returncode
        receipt["test_stdout_tail"] = batch_res.test_stdout_tail
        receipt["test_stderr_tail"] = batch_res.test_stderr_tail

        if batch_res.passed:
            receipt["status"] = "dry_run" if dry_run else "pass"
            receipt["clean_branches"] = list(branch_list)
            receipt["culprit_branches"] = []
            receipt["failure_stage"] = None
            receipt["error_summary"] = ""
            return receipt

        # Full batch failed.
        receipt["status"] = "dry_run" if dry_run else "fail"
        receipt["failure_stage"] = batch_res.failure_stage
        receipt["error_summary"] = batch_res.error_summary

        if len(branch_list) > 1:
            if batch_res.failure_stage == "astra_audit":
                receipt["culprit_branches"] = []
                receipt["clean_branches"] = []
                receipt["bisect_trace"] = []
                receipt["bisect_steps"] = 0
                receipt["error_summary"] = f"{batch_res.error_summary}; unresolved batch attribution"
            else:
                culprits, clean, trace = _bisect_culprits(branch_list, eval_subset)
                receipt["culprit_branches"] = culprits
                receipt["clean_branches"] = clean
                receipt["bisect_trace"] = trace
                receipt["bisect_steps"] = len(trace)
                if culprits:
                    receipt["error_summary"] = (
                        f"{batch_res.error_summary}; isolated culprits={culprits}"
                    )
        else:
            receipt["culprit_branches"] = list(branch_list)
            receipt["clean_branches"] = []

        return receipt
    except Exception as exc:
        receipt["status"] = "fail"
        receipt["failure_stage"] = "internal_error"
        receipt["error_summary"] = f"{type(exc).__name__}: {exc}"
        return receipt
    finally:
        # Defense-in-depth cleanup for any worktree or ref touched during this run.
        for wt_path in sorted(created_wts):
            if wt_path.exists():
                _cleanup_worktree_and_ref(resolved_repo, wt_path, None)
        for ref_name in sorted(created_refs):
            _cleanup_worktree_and_ref(resolved_repo, None, ref_name)
        _run_git(["worktree", "prune"], cwd=resolved_repo, check=False)
        # Remove the container directory only if empty (never rm -rf).
        try:
            if wt_root.is_dir() and not any(wt_root.iterdir()):
                wt_root.rmdir()
        except OSError:
            pass
        leaked_wt, leaked_refs = _count_leaks(resolved_repo, wt_prefix, ref_prefix)
        receipt["leaked_worktrees"] = leaked_wt
        receipt["leaked_refs"] = leaked_refs


def _format_human_summary(receipt: dict[str, Any]) -> str:
    lines = [
        f"merge_train status={receipt['status']} base={receipt['base']} branches={receipt['branches']}",
        f"  clean={receipt['clean_branches']} culprits={receipt['culprit_branches']}",
        f"  failure_stage={receipt['failure_stage']} risk_score={receipt['risk_score']} high_risk_files={receipt['high_risk_files']}",
        f"  ast_findings={len(receipt['ast_findings'])} test_returncode={receipt['test_returncode']} bisect_steps={receipt['bisect_steps']}",
        f"  leaked_worktrees={receipt['leaked_worktrees']} leaked_refs={receipt['leaked_refs']}",
    ]
    if receipt.get("immutable_rail_violations"):
        lines.append(f"  immutable_rail_violations={len(receipt['immutable_rail_violations'])}")
    if receipt.get("error_summary"):
        lines.append(f"  error={receipt['error_summary']}")
    return "\n".join(lines)


def _format_compact_summary(receipt: dict[str, Any]) -> dict[str, Any]:
    """Return a compact JSON-serializable summary dict (<2KB) for a merge train receipt."""
    summary: dict[str, Any] = {
        "status": receipt.get("status"),
        "base": receipt.get("base"),
        "branch_count": len(receipt.get("branches") or []),
        "clean_count": len(receipt.get("clean_branches") or []),
        "culprit_count": len(receipt.get("culprit_branches") or []),
        "failure_stage": receipt.get("failure_stage"),
        "risk_score": receipt.get("risk_score", 0),
        "high_risk_count": len(receipt.get("high_risk_files") or []),
        "ast_findings_count": len(receipt.get("ast_findings") or []),
        "test_returncode": receipt.get("test_returncode"),
        "bisect_steps": receipt.get("bisect_steps", 0),
        "leaked_worktrees": receipt.get("leaked_worktrees", 0),
        "leaked_refs": receipt.get("leaked_refs", 0),
    }
    if receipt.get("immutable_rail_violations"):
        summary["immutable_rail_violations_count"] = len(receipt["immutable_rail_violations"])
    err = receipt.get("error_summary")
    if err:
        summary["error_summary"] = str(err)[:200]
    return summary


def filter_queue_entries(
    entries: Sequence[dict[str, Any]],
    *,
    ready_only: bool = False,
) -> list[dict[str, Any]]:
    """Filter PR queue entries, optionally keeping only CI-green mergeable PRs."""
    if not ready_only:
        return list(entries)
    ta = _load_train_autopilot()
    result: list[dict[str, Any]] = []
    for entry in entries:
        if str(entry.get("mergeable") or "").upper() != "MERGEABLE":
            continue
        if "ready" in entry:
            if not entry.get("ready"):
                continue
        elif "statusCheckRollup" in entry:
            rollup = entry.get("statusCheckRollup") or []
            if not rollup:
                continue
            if any(not ta._check_rollup_entry(item)[0] for item in rollup):
                continue
        else:
            continue
        result.append(entry)
    return result


def _format_queue_status(
    entries: Sequence[dict[str, Any]],
    *,
    ready_only: bool = False,
) -> str:
    """Format PR queue entries as compact human-readable lines."""
    filtered = filter_queue_entries(entries, ready_only=ready_only)
    if not filtered:
        return "merge_train status: no ready PRs" if ready_only else "merge_train status: no open PRs"
    lines: list[str] = []
    for entry in filtered:
        num = entry.get("number")
        mergeable = entry.get("mergeable", "UNKNOWN")
        ready = entry.get("ready", False)
        head_sha = str(entry.get("head_sha") or entry.get("headRefOid") or "")[:8]
        reasons = entry.get("reasons") or []
        line = f"#{num} {mergeable} ready={ready} sha={head_sha}"
        if reasons:
            line += f" reasons={','.join(str(r) for r in reasons)}"
        lines.append(line)
    return "\n".join(lines)


def _extract_pr_numbers(items: Any) -> list[int | str]:
    """Extract PR numbers from a sequence of friction-signal dicts or raw identifiers."""
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        return []
    nums: list[int | str] = []
    for item in items:
        if isinstance(item, dict):
            num = item.get("pr_number", item.get("pr", item.get("number")))
            if num is not None:
                nums.append(num)
        elif item is not None:
            nums.append(item)
    return nums


def _format_friction_summary_line(signals: Any) -> str:
    """Format a concise summary line for red_pr_stalled and green_pr_starved signals."""
    red_items = signals.get("red_pr_stalled") if isinstance(signals, dict) else []
    green_items = signals.get("green_pr_starved") if isinstance(signals, dict) else []
    red_list = red_items if isinstance(red_items, list) else []
    green_list = green_items if isinstance(green_items, list) else []
    red_nums = _extract_pr_numbers(red_list)
    green_nums = _extract_pr_numbers(green_list)
    red_str = ",".join(f"#{n}" for n in red_nums) if red_nums else "none"
    green_str = ",".join(f"#{n}" for n in green_nums) if green_nums else "none"
    return (
        f"friction_radar: red_pr_stalled={len(red_list)} ({red_str}) "
        f"green_pr_starved={len(green_list)} ({green_str})"
    )


def _load_prs_json(path_str: str) -> list[dict[str, Any]]:
    """Load PR records from a JSON file containing a list or {\"prs\": [...]} dict."""
    raw = json.loads(Path(path_str).read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("prs"), list):
        return raw["prs"]
    raise ValueError(f"--prs-json must contain a JSON list or {{\"prs\": [...]}} dict: {path_str}")


_NON_FRICTION_COUNT_KEYS: frozenset[str] = frozenset({
    "emitted_alerts",
    "suppressed_alerts",
    "total",
    "alerts_emitted",
})


def _count_friction_alerts(result: Any) -> int:
    """Count total friction alerts from a friction-radar result dictionary."""
    if not isinstance(result, dict):
        return 0
    alerts = result.get("alerts")
    if isinstance(alerts, list):
        return len(alerts)
    alarms = result.get("alarms")
    if isinstance(alarms, list):
        return len(alarms)
    counts = result.get("counts")
    if isinstance(counts, dict):
        total = 0
        for key, val in counts.items():
            if key in _NON_FRICTION_COUNT_KEYS:
                continue
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                total += int(val)
        return total
    red = result.get("red_pr_stalled")
    green = result.get("green_pr_starved")
    return (len(red) if isinstance(red, list) else 0) + (len(green) if isinstance(green, list) else 0)


def _format_friction_radar_human(result: Any, total: int) -> str:
    """Format concise human-readable summary lines for friction-radar output."""
    if not isinstance(result, dict):
        return f"friction_radar: alerts={total}"
    lines = [f"friction_radar: alerts={total}"]
    if isinstance(result.get("red_pr_stalled"), list) or isinstance(result.get("green_pr_starved"), list):
        lines.append(_format_friction_summary_line(result))
    elif isinstance(result.get("counts"), dict):
        parts = " ".join(f"{k}={v}" for k, v in sorted(result["counts"].items()))
        if parts:
            lines.append(f"  counts: {parts}")
    alerts = result.get("alerts")
    if isinstance(alerts, list):
        for alert in alerts:
            if isinstance(alert, dict):
                fc = alert.get("friction_class") or alert.get("kind") or "ALERT"
                pr_num = alert.get("pr_number", alert.get("pr"))
                target = f" pr=#{pr_num}" if pr_num is not None else ""
                lines.append(f"  - {fc}{target}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="merge_train.py",
        description="Optimistic Git worktree merge train, AST drift validator, and risk gate.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run speculative batch merge train against a base branch.")
    run_p.add_argument("--branches", nargs="+", required=True, help="Branch names/refs to merge speculatively.")
    run_p.add_argument("--base", default="main", help="Base branch/ref to merge against (default: main).")
    run_p.add_argument("--test-cmd", default=None, help="Test command executed inside the ephemeral worktree (omit to auto-select impacted pytest targets via ci_router or repo default_test_cmd; pass \"\" to skip).")
    run_p.add_argument("--dry-run", action="store_true", help="Check mergeability, AST drift, and risk without running tests/risk gate; exit 0.")
    run_p.add_argument("--json", action="store_true", help="Print structured graveyard-ready receipt JSON to stdout.")
    run_p.add_argument("--summary", action="store_true", help="Print compact single-line JSON summary of the merge train receipt (<2KB).")
    run_p.add_argument("--risk-gate", action="store_true", help="Invoke peer sniper gate when high-risk paths are touched.")
    run_p.add_argument("--astra-cmd", default="", help="Custom adversarial risk-gate command (overrides invoke_astra_portable.py).")
    run_p.add_argument("--risk-threshold", type=int, default=1, help="Minimum risk_score required to trigger --risk-gate (default: 1).")
    run_p.add_argument("--worktree-root", type=Path, default=None, help="Directory under which ephemeral worktrees are created.")
    run_p.add_argument("--repo-root", type=Path, default=None, help="Target git repository root (default: cwd).")
    run_p.add_argument("--receipt-out", type=Path, default=None, help="Optional file path to write JSON receipt atomically.")
    run_p.add_argument("--timeout", type=int, default=300, help="Per-command timeout in seconds (default: 300).")
    run_p.add_argument("--crosscheck", action="store_true", default=None, help="Run behavioral crosscheck between merged branches (default: enabled for 2+ branches).")
    run_p.add_argument("--no-crosscheck", dest="crosscheck", action="store_false", help="Disable behavioral crosscheck even for 2+ branches.")
    run_p.add_argument("--crosscheck-policy", choices=("advisory", "gate", "gate_p0"), default=None, help="Policy for behavioral crosscheck verdicts (default: gate_p0 for 2+ branches, advisory otherwise).")
    run_p.add_argument("--crosscheck-cmd", default=None, help="Optional probe command override for behavioral crosscheck.")
    run_p.add_argument("--astra-audit", action="store_true", default=False, help="Run post-test/crosscheck System-2 Astra audit pass.")
    run_p.add_argument("--astra-policy", choices=("gate", "warn", "off"), default=None, help="Policy for System-2 Astra audit (default: gear-dependent).")
    p_status = sub.add_parser("status", help="Inspect open PR merge-train queue status.")
    p_status.add_argument("--repo", default=None, help="GitHub repository (owner/name).")
    p_status.add_argument("--pr", type=int, action="append", dest="prs", help="Explicit PR number(s) to inspect.")
    p_status.add_argument("--branch-prefix", default=None, help="Filter open PRs by head branch prefix.")
    p_status.add_argument("--ready-only", action="store_true", help="Show only CI-green mergeable PRs.")
    p_status.add_argument("--friction-radar", action="store_true", help="Include friction radar signals for stalled/starved PRs.")
    p_status.add_argument("--ops-dir", default=None, help="Optional .ops directory for merge-starvation blocker detection.")
    p_status.add_argument("--json", action="store_true", help="Print JSON list of queue entries to stdout.")

    p_auto = sub.add_parser("autopilot", help="Run PR autopilot state machine.")
    p_auto.add_argument("--repo", default=None, help="GitHub repository (owner/name).")
    p_auto.add_argument("--pr", type=int, action="append", dest="prs", help="Explicit PR number(s) to evaluate.")
    p_auto.add_argument("--branch-prefix", default=None, help="Filter open PRs by head branch prefix.")
    p_auto.add_argument("--interval", type=float, default=15.0, help="Polling interval in seconds (default: 15.0).")
    p_auto.add_argument("--max-cycles", type=int, default=None, help="Maximum polling cycles before exiting.")
    p_auto.add_argument("--once", action="store_true", help="Run a single evaluation cycle and exit.")
    p_auto.add_argument("--execute", action="store_true", help="Execute live merges (default is dry-run).")
    p_auto.add_argument("--require-receipt", action="append", dest="receipts", help="Required receipt name(s) in PR body/metadata.")
    p_auto.add_argument("--friction-radar", action="store_true", help="Evaluate and emit PR friction radar signals each cycle.")
    p_auto.add_argument("--ops-dir", default=None, help="Optional .ops directory for merge-starvation blocker detection.")

    p_fr = sub.add_parser("friction-radar", help="Run friction radar over open PRs and ops state.")
    p_fr.add_argument("--repo", default=None, help="GitHub repository (owner/name).")
    p_fr.add_argument("--repo-root", default=".", help="Target git repository root (default: .).")
    p_fr.add_argument("--ops-dir", default=None, help="Optional .ops directory path.")
    p_fr.add_argument("--prs-json", default=None, help="Optional JSON file containing PR list or {\"prs\": [...]} dict.")
    p_fr.add_argument("--emit-alerts", action="store_true", help="Persist detected friction alerts to ops state.")
    p_fr.add_argument("--dry-run", action="store_true", help="Run without writing alerts and always exit 0.")
    p_fr.add_argument("--fail-on-friction", action="store_true", help="Exit 1 when friction alerts are detected (unless --dry-run).")
    p_fr.add_argument("--json", action="store_true", help="Print JSON result to stdout.")

    p_diag = sub.add_parser("diagnose-pr", help="Diagnose failed CI checks on a PR.")
    p_diag.add_argument("--pr", type=int, required=True, help="PR number to diagnose.")
    p_diag.add_argument("--repo", default=None, help="GitHub repository (owner/name).")
    p_diag.add_argument("--output-dir", default=None, help="Directory to write diagnosis.json and sniper_brief.md.")

    p_stack = sub.add_parser("speculative-stack", help="Build speculative integration ref.")
    p_stack.add_argument("--base-ref", required=True, help="Base git ref (e.g. origin/main).")
    p_stack.add_argument("--branch", action="append", required=True, dest="branches", help="Branch(es) to stack speculatively.")
    p_stack.add_argument("--target-ref", default="refs/heads/speculative/next", help="Target ref to update on success.")
    p_stack.add_argument("--repo-dir", default=".", help="Git repository directory (default: .).")

    p_rel = sub.add_parser("release", help="Run the full release train.")
    p_rel.add_argument("--version", required=True, help="Release semver X.Y.Z.")
    p_rel.add_argument("--base-ref", default="origin/main", help="Base git ref (default: origin/main).")
    p_rel.add_argument("--dry-run", action="store_true", help="Run in dry-run mode (default).")
    p_rel.add_argument("--execute", action="store_true", help="Execute live release actions.")
    p_rel.add_argument("--draft-notes", action="store_true", help="Create draft release notes.")
    p_rel.add_argument("--skip-canary", action="store_true", help="Skip cold-canary verification.")
    p_rel.add_argument("--dist-dir", type=Path, default=None, help="Distribution output directory.")
    p_rel.add_argument("--repo-root", type=Path, default=Path("."), help="Target git repository root (default: .).")
    p_rel.add_argument("--json", action="store_true", help="Print JSON result to stdout.")

    p_rel_cut = sub.add_parser("release-cut", help="Cut a release branch.")
    p_rel_cut.add_argument("--version", required=True, help="Release semver X.Y.Z.")
    p_rel_cut.add_argument("--base-ref", default="origin/main", help="Base git ref (default: origin/main).")
    p_rel_cut.add_argument("--dry-run", action="store_true", help="Run in dry-run mode (default).")
    p_rel_cut.add_argument("--execute", action="store_true", help="Execute live release actions.")
    p_rel_cut.add_argument("--repo-root", type=Path, default=Path("."), help="Target git repository root (default: .).")
    p_rel_cut.add_argument("--json", action="store_true", help="Print JSON result to stdout.")

    p_rel_ver = sub.add_parser("release-verify", help="Build, attest, and verify a release.")
    p_rel_ver.add_argument("--version", required=True, help="Release semver X.Y.Z.")
    p_rel_ver.add_argument("--base-ref", default="origin/main", help="Base git ref (default: origin/main).")
    p_rel_ver.add_argument("--dry-run", action="store_true", help="Run in dry-run mode (default).")
    p_rel_ver.add_argument("--execute", action="store_true", help="Execute live release actions.")
    p_rel_ver.add_argument("--draft-notes", action="store_true", help="Create draft release notes.")
    p_rel_ver.add_argument("--skip-canary", action="store_true", help="Skip cold-canary verification.")
    p_rel_ver.add_argument("--dist-dir", type=Path, default=None, help="Distribution output directory.")
    p_rel_ver.add_argument("--repo-root", type=Path, default=Path("."), help="Target git repository root (default: .).")
    p_rel_ver.add_argument("--json", action="store_true", help="Print JSON result to stdout.")

    p_rel_pub = sub.add_parser("release-publish", help="Publish a release tag.")
    p_rel_pub.add_argument("--version", required=True, help="Release semver X.Y.Z.")
    p_rel_pub.add_argument("--base-ref", default="origin/main", help="Base git ref (default: origin/main).")
    p_rel_pub.add_argument("--dry-run", action="store_true", help="Run in dry-run mode (default).")
    p_rel_pub.add_argument("--execute", action="store_true", help="Execute live release actions.")
    p_rel_pub.add_argument("--dist-dir", type=Path, default=None, help="Distribution output directory.")
    p_rel_pub.add_argument("--repo-root", type=Path, default=Path("."), help="Target git repository root (default: .).")
    p_rel_pub.add_argument("--json", action="store_true", help="Print JSON result to stdout.")

    p_drain = sub.add_parser("drain", help="One-pass deterministic PR merge queue drain.")
    p_drain.add_argument("--prs", nargs="+", required=True, help="PR numbers (space- or comma-separated).")
    p_drain.add_argument("--repo", default=None, help="GitHub repository (owner/name).")
    p_drain.add_argument("--auto-merge", action="store_true", help="Enable auto-merge for IN_PROGRESS PRs.")
    p_drain.add_argument("--dry-run", action="store_true", help="Evaluate PRs without merging.")
    p_drain.add_argument("--json", action="store_true", help="Emit JSON receipt to stdout.")

    sub.add_parser("stream", help="Run continuous PR merge train stream.")
    sub.add_parser("recover", help="Recover merge train state after crash or stale lock.")
    sub.add_parser("lock-status", help="Inspect merge train lock status.")
    sub.add_parser("release-status", help="Inspect release train status.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv:
        sub_cmd = raw_argv[0]
        sub_argv = raw_argv[1:]
        if sub_cmd == "drain":
            return int(_load_fractalpus_submodule("train_autopilot").run_drain_cli(sub_argv))
        if sub_cmd == "stream":
            return int(_load_fractalpus_submodule("train_autopilot").run_stream_cli(sub_argv))
        if sub_cmd == "recover":
            return int(_load_fractalpus_submodule("train_state").run_recover_cli(sub_argv))
        if sub_cmd == "lock-status":
            return int(_load_fractalpus_submodule("train_state").run_lock_status_cli(sub_argv))
        if sub_cmd == "release-status":
            return int(_load_fractalpus_submodule("release_train").status_main(sub_argv))

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "run":
        if args.risk_gate and args.dry_run:
            print("[merge_train] note: --dry-run skips executing --risk-gate command.", file=sys.stderr)
        receipt = run_merge_train(
            branches=args.branches,
            base=args.base,
            test_cmd=args.test_cmd,
            dry_run=args.dry_run,
            risk_gate=args.risk_gate,
            astra_cmd=args.astra_cmd,
            risk_threshold=args.risk_threshold,
            worktree_root=args.worktree_root,
            repo_root=args.repo_root,
            timeout=args.timeout,
            crosscheck=args.crosscheck,
            crosscheck_policy=args.crosscheck_policy,
            crosscheck_cmd=args.crosscheck_cmd,
            astra_audit=args.astra_audit,
            astra_policy=args.astra_policy,
        )
        if args.receipt_out is not None:
            _write_receipt_atomic(args.receipt_out, receipt)
        if args.json:
            print(json.dumps(receipt, indent=2), flush=True)
        elif args.summary:
            _emit_summary(_format_compact_summary(receipt))
        else:
            print(_format_human_summary(receipt), flush=True)

        if receipt.get("failure_stage") == "immutable_rail":
            return 3
        if args.dry_run:
            return 0
        return 0 if receipt["status"] == "pass" else 1

    if args.command == "status":
        ta = _load_train_autopilot()
        if args.friction_radar:
            engine = ta.AutopilotEngine(
                repo=args.repo,
                pr_numbers=args.prs,
                branch_prefix=args.branch_prefix,
                dry_run=True,
                friction_radar=True,
                ops_dir=args.ops_dir,
            )
        else:
            engine = ta.AutopilotEngine(
                repo=args.repo,
                pr_numbers=args.prs,
                branch_prefix=args.branch_prefix,
                dry_run=True,
            )
        prs = engine.fetch_candidate_prs()
        overlaps = engine.compute_overlap_matrix(prs)
        entries = [
            engine.evaluate_pr(
                pr,
                overlapping_prs=overlaps.get(int(pr["number"])),
            ).to_dict()
            for pr in prs
        ]
        filtered = filter_queue_entries(entries, ready_only=args.ready_only)
        if args.friction_radar:
            signals = ta.evaluate_pr_friction_signals(prs, ops_dir=args.ops_dir)
            if args.json:
                print(
                    json.dumps({"entries": filtered, "friction_radar": signals}, indent=2),
                    flush=True,
                )
            else:
                print(_format_queue_status(entries, ready_only=args.ready_only), flush=True)
                print(_format_friction_summary_line(signals), flush=True)
        elif args.json:
            print(json.dumps(filtered, indent=2), flush=True)
        else:
            print(_format_queue_status(entries, ready_only=args.ready_only), flush=True)
        return 0

    if args.command == "autopilot":
        ta = _load_train_autopilot()
        engine_kwargs: dict[str, Any] = {
            "repo": args.repo,
            "pr_numbers": args.prs,
            "branch_prefix": args.branch_prefix,
            "required_receipts": args.receipts,
            "dry_run": not args.execute,
            "interval": args.interval,
            "max_cycles": args.max_cycles,
        }
        if args.friction_radar:
            engine_kwargs["friction_radar"] = True
            if args.ops_dir is not None:
                engine_kwargs["ops_dir"] = args.ops_dir
        engine = ta.AutopilotEngine(**engine_kwargs)
        events = engine.run(once=args.once)
        print(json.dumps(events, indent=2), flush=True)
        return 0

    if args.command == "friction-radar":
        try:
            ov = _load_sibling_module("org_vitals", base_dir=Path(__file__).resolve().parent)
        except Exception:
            ov = None
        run_fn = getattr(ov, "run_friction_radar", None) if ov is not None else None
        if callable(run_fn):
            prs_data = _load_prs_json(args.prs_json) if args.prs_json is not None else None
            candidate_kwargs: dict[str, Any] = {
                "repo": args.repo,
                "repo_root": args.repo_root,
                "ops_dir": args.ops_dir,
                "emit_alerts": bool(args.emit_alerts and not args.dry_run),
                "dry_run": args.dry_run,
                "fetch_live_prs": (prs_data is None),
            }
            if prs_data is not None:
                candidate_kwargs["prs"] = prs_data
            sig = inspect.signature(run_fn)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            call_kwargs = {
                k: v
                for k, v in candidate_kwargs.items()
                if has_var_kw or (k in params and params[k].kind != inspect.Parameter.POSITIONAL_ONLY)
            }
            result = run_fn(**call_kwargs)
            total = _count_friction_alerts(result)
            if args.json:
                print(json.dumps(result, indent=2), flush=True)
            else:
                print(_format_friction_radar_human(result, total), flush=True)
            if args.fail_on_friction and not args.dry_run and total > 0:
                return 1
            return 0
        fwd_argv: list[str] = []
        if args.repo is not None:
            fwd_argv.extend(["--repo", str(args.repo)])
        if args.repo_root is not None:
            fwd_argv.extend(["--repo-root", str(args.repo_root)])
        if args.ops_dir is not None:
            fwd_argv.extend(["--ops-dir", str(args.ops_dir)])
        if args.prs_json is not None:
            fwd_argv.extend(["--prs-json", str(args.prs_json)])
        if args.emit_alerts:
            fwd_argv.append("--emit-alerts")
        if args.dry_run:
            fwd_argv.append("--dry-run")
        if args.fail_on_friction:
            fwd_argv.append("--fail-on-friction")
        if args.json:
            fwd_argv.append("--json")
        return int(_load_train_autopilot().run_friction_radar_cli(fwd_argv))

    if args.command == "diagnose-pr":
        ta = _load_train_autopilot()
        diag = ta.diagnose_failed_pr(args.pr, repo=args.repo, output_dir=args.output_dir)
        print(json.dumps(diag, indent=2), flush=True)
        return 0

    if args.command == "speculative-stack":
        ta = _load_train_autopilot()
        res = ta.build_speculative_stack(
            args.base_ref,
            args.branches,
            target_ref=args.target_ref,
            repo_dir=args.repo_dir,
        )
        print(json.dumps(res, indent=2), flush=True)
        return 0 if res.get("ok") else 1

    if args.command in ("release", "release-cut", "release-verify", "release-publish"):
        ta = _load_train_autopilot()
        dry_run = True if args.dry_run else (not args.execute)
        if args.command == "release":
            res = ta.release_run(
                args.version,
                base_ref=args.base_ref,
                repo_root=args.repo_root,
                dist_dir=args.dist_dir,
                dry_run=dry_run,
                draft_notes=args.draft_notes,
                skip_canary=args.skip_canary,
                json_output=args.json,
            )
        elif args.command == "release-cut":
            res = ta.release_cut(
                args.version,
                base_ref=args.base_ref,
                repo_root=args.repo_root,
                dry_run=dry_run,
            )
        elif args.command == "release-verify":
            res = ta.release_verify(
                args.version,
                base_ref=args.base_ref,
                repo_root=args.repo_root,
                dist_dir=args.dist_dir,
                dry_run=dry_run,
                draft_notes=args.draft_notes,
                skip_canary=args.skip_canary,
            )
        else:
            res = ta.release_publish(
                args.version,
                base_ref=args.base_ref,
                repo_root=args.repo_root,
                dist_dir=args.dist_dir,
                dry_run=dry_run,
            )
        if args.json:
            print(json.dumps(res.to_dict(), indent=2), flush=True)
        else:
            status = "OK" if res.ok else "FAILED"
            summary = f"[{args.command}] {status} version={res.version} tag={res.tag} state={res.state}"
            if res.error:
                summary += f" error={res.error}"
            print(summary, flush=True)
        return 0 if res.ok else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
