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
import importlib
import json
import os
import secrets
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

# High-risk security and orchestration paths requiring adversarial review under --risk-gate.
HIGH_RISK_EXACT_FILES: frozenset[str] = frozenset({
    "scripts/fractalpus_cli.py",
    "scripts/org_bus.py",
    "scripts/config_loader.py",
    "scripts/pcp_engine.py",
    "contract.sha256",
    "pyproject.toml",
})
HIGH_RISK_PREFIXES: tuple[str, ...] = (
    "hooks/",
)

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


def _run_shell_cmd(
    cmd: str,
    *,
    cwd: Path,
    timeout: int = 300,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            shell=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )
        return proc.returncode, _tail(proc.stdout), _tail(proc.stderr)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        suffix = f"\n[merge_train] command timed out after {timeout}s"
        return 124, _tail(out), _tail(err + suffix)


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


def validate_ast_drift(wt_path: Path, base_sha: str) -> list[dict[str, Any]]:
    """Compare Python files modified/deleted between base_sha and HEAD for breaking AST drift."""
    changed = _get_changed_files_status(wt_path, base_sha)
    py_changed = [(st, rel) for st, rel in changed if rel.endswith(".py") and st in ("M", "D", "A")]
    if not py_changed:
        return []

    findings: list[dict[str, Any]] = []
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

    return findings


def assess_risk(touched_files: Sequence[str]) -> tuple[int, list[str]]:
    """Score touched files against high-risk security/orchestration paths."""
    high_risk: set[str] = set()
    for raw in touched_files:
        norm = _norm_rel(raw)
        if norm in HIGH_RISK_EXACT_FILES or any(norm.startswith(p) for p in HIGH_RISK_PREFIXES):
            high_risk.add(norm)
    ordered = sorted(high_risk)
    return len(ordered), ordered


def _default_worktree_root(repo_root: Path) -> Path:
    parent = repo_root.parent
    # Keep worktrees on the same drive/filesystem as repo_root whenever possible.
    if parent != repo_root and parent.exists():
        return parent / f"{repo_root.name}-merge-train-wt"
    return Path(tempfile.gettempdir()) / "fractalpus-merge-train-wt"


def _build_default_astra_cmd(
    *,
    wt_path: Path,
    repo_root: Path,
    high_risk_files: Sequence[str],
    base: str,
) -> str:
    script = wt_path / "scripts" / "invoke_astra_portable.py"
    if not script.is_file():
        script = repo_root / "scripts" / "invoke_astra_portable.py"
    files_str = ", ".join(high_risk_files)
    prompt = (
        f"Audit high-risk merge train changes against {base} in files: {files_str}. "
        "Report any P0/P1 security, safety-rail, or orchestration regressions."
    )
    return _cmd_from_argv([
        sys.executable, "-B", str(script),
        "--mode", "audit",
        "--cwd", str(wt_path),
        "--prompt", prompt,
    ])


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
        norm_prefix = wt_prefix.replace("\\", "/").lower()
        for line in wt_proc.stdout.splitlines():
            if line.startswith("worktree "):
                wt_str = line[len("worktree "):].strip().replace("\\", "/").lower()
                if norm_prefix in wt_str:
                    leaked_wt += 1

    ref_proc = _run_git(["for-each-ref", "--format=%(refname)", "refs/heads/_train/"], cwd=repo_root, check=False)
    leaked_refs = 0
    if ref_proc.returncode == 0:
        full_prefix = f"refs/heads/{ref_prefix}_"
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
    if policy != "gate":
        return (True, None)
    verdict = crosscheck_result.get("verdict")
    if verdict != "no_interaction_in_probes":
        return (False, f"behavioral crosscheck failed under gate policy: verdict={verdict}")
    return (True, None)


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
    """Invoke behavioral_crosscheck when at least two branches are evaluated."""
    if len(branches) < 2:
        return {
            "enabled": True,
            "verdict": "no_interaction_in_probes",
            "policy": crosscheck_policy,
            "probes_coverage": {"total": 0, "executed": 0, "skipped": 0},
            "note": "single_branch_or_empty",
        }
    try:
        _bc = importlib.import_module("behavioral_crosscheck")
        ProbeSpec = _bc.ProbeSpec
        run_crosscheck = _bc.run_crosscheck
    except (ImportError, AttributeError):
        return {
            "enabled": True,
            "verdict": "inconclusive_env_error",
            "inconclusive_reason": "behavioral_crosscheck module unavailable",
            "policy": crosscheck_policy,
            "passed": False,
        }

    probe_cmd = (crosscheck_cmd if crosscheck_cmd is not None else test_cmd) or ""
    if not probe_cmd.strip():
        return {
            "enabled": True,
            "verdict": "inconclusive_env_error",
            "inconclusive_reason": "empty crosscheck probe command",
            "policy": crosscheck_policy,
            "passed": False,
        }

    probes = [
        ProbeSpec(
            probe_id="train_contract",
            contract="merge_train_probe",
            cmd=probe_cmd,
            timeout_s=timeout,
        )
    ]
    res = run_crosscheck(
        base=base,
        branch_a=branches[0],
        branch_b=branches[1],
        probes=probes,
        repo_root=repo_root,
        worktree_root=worktree_root,
        timeout_s=timeout,
    )
    out = dict(res) if isinstance(res, dict) else {"raw_result": res}
    out["enabled"] = True
    out["policy"] = crosscheck_policy
    return out


def _maybe_run_jev_pr_gate_advisory(
    *,
    repo_root: Path,
    base: str,
    branches: Sequence[str],
    high_risk_files: Sequence[str],
    risk_score: int,
) -> dict[str, Any] | None:
    """Strictly fail-open, config-gated advisory Jev PR gate hook (W105-J)."""
    try:
        config_loader = importlib.import_module("config_loader")

        if hasattr(config_loader, "resolve_jev_config"):
            jev_cfg = config_loader.resolve_jev_config(cwd=repo_root)
            enabled = bool(jev_cfg.get("live_hooks", {}).get("merge_train_pr_gate", False))
        else:
            cfg = config_loader.load_config(cwd=repo_root)
            enabled = bool(cfg.get("jev", {}).get("live_hooks", {}).get("merge_train_pr_gate", False))
        if not enabled:
            return None

        jev_adapter = importlib.import_module("jev_adapter")

        if not hasattr(jev_adapter, "compute_judgment_cache_key"):
            return None
        if not jev_adapter.is_configured():
            return None

        jev_gates = importlib.import_module("jev_gates")

        return jev_gates.evaluate_pr_gate(
            base=base,
            branches=list(branches),
            high_risk_files=list(high_risk_files),
            risk_score=risk_score,
            live=True,
        )
    except Exception:
        return None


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
) -> EvalResult:
    suffix = "batch" if step_idx == 0 else f"b{step_idx}"
    ref_name = f"_train/{run_id}_{suffix}"
    wt_path = worktree_root / f"_train_{run_id}_{suffix}"
    worktree_root.mkdir(parents=True, exist_ok=True)
    created_refs.add(ref_name)
    created_wts.add(wt_path)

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

        # 2. Compute touched files & risk score.
        changed = _get_changed_files_status(wt_path, base_sha)
        touched_files = [rel for _, rel in changed]
        risk_score, high_risk_files = assess_risk(touched_files)
        result.risk_score = risk_score
        result.high_risk_files = high_risk_files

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

        # 4. Uncorrelated dual-family adversarial risk gate.
        if risk_gate and risk_score >= risk_threshold:
            print(
                f"[merge_train] risk_gate triggered (score={risk_score}): "
                f"high_risk_files={high_risk_files}",
                file=sys.stderr,
                flush=True,
            )
            cmd = astra_cmd or _build_default_astra_cmd(
                wt_path=wt_path,
                repo_root=repo_root,
                high_risk_files=high_risk_files,
                base=base,
            )
            rc, out_t, err_t = _run_shell_cmd(
                cmd,
                cwd=wt_path,
                timeout=timeout,
                extra_env={
                    "MERGE_TRAIN_HIGH_RISK_FILES": ",".join(high_risk_files),
                    "MERGE_TRAIN_RISK_SCORE": str(risk_score),
                    "MERGE_TRAIN_BASE": base,
                },
            )
            result.risk_gate_result = {
                "triggered": True,
                "reason": "risk_threshold_exceeded",
                "command": cmd,
                "returncode": rc,
                "stdout_tail": out_t,
                "stderr_tail": err_t,
            }
            if rc != 0:
                result.failure_stage = "risk_gate"
                result.error_summary = (
                    f"risk gate failed (rc={rc}) for high-risk files: {', '.join(high_risk_files)}"
                )
                return result

        jev_advisory = _maybe_run_jev_pr_gate_advisory(
            repo_root=repo_root,
            base=base,
            branches=branches,
            high_risk_files=high_risk_files,
            risk_score=risk_score,
        )
        if jev_advisory is not None:
            result.risk_gate_result["jev_advisory"] = jev_advisory

        # 5. Execute verification command inside the ephemeral worktree.
        if test_cmd:
            rc, out_t, err_t = _run_shell_cmd(test_cmd, cwd=wt_path, timeout=timeout)
            result.test_returncode = rc
            result.test_stdout_tail = out_t
            result.test_stderr_tail = err_t
            if rc != 0:
                result.failure_stage = "test"
                result.error_summary = f"test command exited with code {rc}"
                return result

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
    test_cmd: str = "",
    dry_run: bool = False,
    risk_gate: bool = False,
    astra_cmd: str = "",
    risk_threshold: int = 1,
    worktree_root: Path | None = None,
    repo_root: Path | None = None,
    timeout: int = 300,
    crosscheck: bool = False,
    crosscheck_policy: str = "advisory",
    crosscheck_cmd: str | None = None,
) -> dict[str, Any]:
    """Execute the optimistic merge train and return a graveyard-ready receipt dict."""
    ts_utc = _utc_now_iso()
    branch_list = [b.strip() for b in branches if b.strip()]
    base_ref = base.strip() or "main"

    if not branch_list:
        raise ValueError("At least one branch must be supplied via --branches.")

    raw_root = (repo_root or Path.cwd()).resolve()
    top_proc = _run_git(["rev-parse", "--show-toplevel"], cwd=raw_root, check=False)
    resolved_repo = Path(top_proc.stdout.strip()).resolve() if top_proc.returncode == 0 else raw_root
    wt_root = (worktree_root.resolve() if worktree_root is not None else _default_worktree_root(resolved_repo))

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
            "policy": crosscheck_policy,
        },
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
        for br in branch_list:
            proc = _run_git(["rev-parse", "--verify", f"{br}^{{commit}}"], cwd=resolved_repo, check=False)
            if proc.returncode != 0:
                missing_branches.append(br)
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
                test_cmd=test_cmd,
                dry_run=dry_run,
                risk_gate=risk_gate,
                astra_cmd=astra_cmd,
                risk_threshold=risk_threshold,
                timeout=timeout,
                created_refs=created_refs,
                created_wts=created_wts,
                crosscheck=crosscheck,
                crosscheck_policy=crosscheck_policy,
                crosscheck_cmd=crosscheck_cmd,
            )

        batch_res = eval_subset(branch_list)
        receipt["ast_findings"] = batch_res.ast_findings
        receipt["conflict_files"] = batch_res.conflict_files
        receipt["risk_score"] = batch_res.risk_score
        receipt["high_risk_files"] = batch_res.high_risk_files
        receipt["risk_gate_result"] = batch_res.risk_gate_result
        receipt["crosscheck_result"] = batch_res.crosscheck_result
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
    if receipt.get("error_summary"):
        lines.append(f"  error={receipt['error_summary']}")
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
    run_p.add_argument("--test-cmd", default="", help="Test command executed inside the ephemeral worktree.")
    run_p.add_argument("--dry-run", action="store_true", help="Check mergeability, AST drift, and risk without running tests/risk gate; exit 0.")
    run_p.add_argument("--json", action="store_true", help="Print structured graveyard-ready receipt JSON to stdout.")
    run_p.add_argument("--risk-gate", action="store_true", help="Invoke peer sniper gate when high-risk paths are touched.")
    run_p.add_argument("--astra-cmd", default="", help="Custom adversarial risk-gate command (overrides invoke_astra_portable.py).")
    run_p.add_argument("--risk-threshold", type=int, default=1, help="Minimum risk_score required to trigger --risk-gate (default: 1).")
    run_p.add_argument("--worktree-root", type=Path, default=None, help="Directory under which ephemeral worktrees are created.")
    run_p.add_argument("--repo-root", type=Path, default=None, help="Target git repository root (default: cwd).")
    run_p.add_argument("--receipt-out", type=Path, default=None, help="Optional file path to write JSON receipt atomically.")
    run_p.add_argument("--timeout", type=int, default=300, help="Per-command timeout in seconds (default: 300).")
    run_p.add_argument("--crosscheck", action="store_true", default=False, help="Run behavioral crosscheck between merged branches.")
    run_p.add_argument("--crosscheck-policy", choices=("advisory", "gate"), default="advisory", help="Policy for behavioral crosscheck verdicts (default: advisory).")
    run_p.add_argument("--crosscheck-cmd", default=None, help="Optional probe command override for behavioral crosscheck.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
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
        )
        if args.receipt_out is not None:
            _write_receipt_atomic(args.receipt_out, receipt)
        if args.json:
            print(json.dumps(receipt, indent=2), flush=True)
        else:
            print(_format_human_summary(receipt), flush=True)

        if args.dry_run:
            return 0
        return 0 if receipt["status"] == "pass" else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
