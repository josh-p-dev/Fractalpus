"""AST-driven downstream hollow-organ, zero-caller shelfware & duplicate detector.

Scans Python trees via fast ``os.scandir`` pruning (skipping ``.worktrees``,
``.git``, ``__pycache__``, ``node_modules``, etc.) and generates an
antagonistic rip/unify plan for downstream unhollowing.
"""

from __future__ import annotations

import ast
import hashlib
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".worktrees",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".eggs",
        ".tox",
    }
)

_ENTRYPOINT_FILENAMES: frozenset[str] = frozenset(
    {
        "__init__.py",
        "__main__.py",
        "conftest.py",
        "setup.py",
        "cli.py",
    }
)

_EXEMPT_DECORATOR_NAMES: frozenset[str] = frozenset(
    {
        "abstractmethod",
        "overload",
        "abstractclassmethod",
        "abstractstaticmethod",
    }
)


@dataclass(frozen=True)
class HollowStubFinding:
    """A function or method whose body is hollow (stub / trivial constant)."""

    file_path: str
    symbol: str
    lineno: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_path": self.file_path,
            "symbol": self.symbol,
            "lineno": self.lineno,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ZeroCallerModuleFinding:
    """A non-entrypoint module with zero incoming imports across the scanned tree."""

    file_path: str
    module_name: str
    reason: str = "zero_incoming_callers"

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_path": self.file_path,
            "module_name": self.module_name,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DuplicateImplFinding:
    """Two non-trivial functions sharing high structural AST similarity."""

    left_file: str
    left_symbol: str
    left_lineno: int
    right_file: str
    right_symbol: str
    right_lineno: int
    similarity: float
    fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "left_file": self.left_file,
            "left_symbol": self.left_symbol,
            "left_lineno": self.left_lineno,
            "right_file": self.right_file,
            "right_symbol": self.right_symbol,
            "right_lineno": self.right_lineno,
            "similarity": round(self.similarity, 4),
            "fingerprint": self.fingerprint,
        }


@dataclass(frozen=True)
class RipUnifyAction:
    """Concrete antagonistic rip/unify action derived from unhollow findings."""

    action_kind: str  # RIP_SHELFWARE | UNHOLLOW_STUB | UNIFY_DUPLICATE
    target_files: tuple[str, ...]
    symbols: tuple[str, ...]
    rationale: str
    priority: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_kind": self.action_kind,
            "target_files": list(self.target_files),
            "symbols": list(self.symbols),
            "rationale": self.rationale,
            "priority": self.priority,
        }


@dataclass
class UnhollowReport:
    """Full result of an unhollow scan plus antagonistic rip/unify plan."""

    root: str
    scanned_files: int
    elapsed_ms: float
    hollow_stubs: list[HollowStubFinding] = field(default_factory=list)
    zero_caller_modules: list[ZeroCallerModuleFinding] = field(default_factory=list)
    duplicate_implementations: list[DuplicateImplFinding] = field(default_factory=list)
    rip_unify_plan: list[RipUnifyAction] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "scanned_files": self.scanned_files,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "hollow_stubs": [f.to_dict() for f in self.hollow_stubs],
            "zero_caller_modules": [f.to_dict() for f in self.zero_caller_modules],
            "duplicate_implementations": [f.to_dict() for f in self.duplicate_implementations],
            "rip_unify_plan": [a.to_dict() for a in self.rip_unify_plan],
        }


def _iter_python_files(root: Path, skip_dirs: frozenset[str]) -> list[Path]:
    """Fast recursive os.scandir traversal pruning skipped directories."""
    results: list[Path] = []
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if name in skip_dirs or name.startswith(".") and name in skip_dirs:
                            continue
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False) and name.endswith(".py"):
                        results.append(Path(entry.path))
        except OSError:
            continue
    results.sort()
    return results


def _path_to_module(rel_path: Path) -> str:
    parts = list(rel_path.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def _has_exempt_decorator(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        if isinstance(dec, ast.Name) and dec.id in _EXEMPT_DECORATOR_NAMES:
            return True
        if isinstance(dec, ast.Attribute) and dec.attr in _EXEMPT_DECORATOR_NAMES:
            return True
    return False


def _is_protocol_class(cls_node: ast.ClassDef) -> bool:
    for base in cls_node.bases:
        if isinstance(base, ast.Name) and base.id == "Protocol":
            return True
        if isinstance(base, ast.Attribute) and base.attr == "Protocol":
            return True
    return False


def _is_trivial_constant_expr(expr: ast.expr | None) -> bool:
    if expr is None:
        return True
    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)) and not expr.elts:
        return True
    return bool(isinstance(expr, ast.Dict) and not expr.keys)


def _classify_hollow_body(body: list[ast.stmt]) -> str | None:
    """Return hollow reason string if body is a stub, else None."""
    stmts = _strip_docstring(body)
    if not stmts:
        return "empty_body"
    if len(stmts) != 1:
        return None
    stmt = stmts[0]
    if isinstance(stmt, ast.Pass):
        return "pass_stub"
    if (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    ):
        return "ellipsis_stub"
    if isinstance(stmt, ast.Raise):
        exc = stmt.exc
        if isinstance(exc, ast.Name) and exc.id == "NotImplementedError":
            return "not_implemented_stub"
        if (
            isinstance(exc, ast.Call)
            and isinstance(exc.func, ast.Name)
            and exc.func.id == "NotImplementedError"
        ):
            return "not_implemented_stub"
    if isinstance(stmt, ast.Return) and _is_trivial_constant_expr(stmt.value):
        return "trivial_constant_return"
    return None


def _structural_tokens(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    """Extract normalized AST structure tokens ignoring identifiers and docstrings."""
    stmts = _strip_docstring(node.body)
    tokens: list[str] = []

    def _walk(n: ast.AST) -> None:
        kind = type(n).__name__
        if isinstance(n, ast.Constant):
            tokens.append(f"Const:{type(n.value).__name__}")
            return
        if isinstance(n, ast.Name):
            tokens.append("Var")
            return
        if isinstance(n, ast.arg):
            tokens.append("Arg")
            return
        if isinstance(n, ast.Attribute):
            tokens.append(f"Attr:{n.attr}")
            _walk(n.value)
            return
        tokens.append(kind)
        for child in ast.iter_child_nodes(n):
            _walk(child)

    for s in stmts:
        _walk(s)
    return tokens


def _shingles(tokens: list[str], k: int = 3) -> set[tuple[str, ...]]:
    if len(tokens) < k:
        return {tuple(tokens)} if tokens else set()
    return {tuple(tokens[i : i + k]) for i in range(len(tokens) - k + 1)}


def _jaccard(a: set[tuple[str, ...]], b: set[tuple[str, ...]]) -> float:
    if not a and not b:
        return 1.0
    union = len(a | b)
    if union == 0:
        return 0.0
    return len(a & b) / union


def _is_entrypoint_file(rel_path: Path, tree: ast.Module) -> bool:
    name = rel_path.name
    if name in _ENTRYPOINT_FILENAMES:
        return True
    if name.startswith("test_") or name.endswith(("_test.py", "_cmd.py")):
        return True
    for stmt in tree.body:
        if isinstance(stmt, ast.If):
            test = stmt.test
            if (
                isinstance(test, ast.Compare)
                and isinstance(test.left, ast.Name)
                and test.left.id == "__name__"
            ):
                return True
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "COMMAND_SPEC":
                    return True
    return False


def _resolve_relative_module(current_mod: str, level: int, module: str | None) -> str:
    parts = current_mod.split(".") if current_mod else []
    if level > 0:
        # Drop current module leaf + (level - 1) parent packages
        drop = min(len(parts), level)
        base = parts[:-drop] if drop > 0 else parts
    else:
        base = []
    if module:
        base.extend(module.split("."))
    return ".".join(p for p in base if p)


@dataclass
class _FuncSignature:
    file_path: str
    symbol: str
    lineno: int
    tokens: list[str]
    shingles: set[tuple[str, ...]]
    fingerprint: str


class UnhollowEngine:
    """AST-driven detector for hollow stubs, zero-caller shelfware, and duplicates."""

    def __init__(
        self,
        *,
        skip_dirs: frozenset[str] = DEFAULT_SKIP_DIRS,
        duplicate_threshold: float = 0.85,
        min_duplicate_stmts: int = 3,
    ) -> None:
        self.skip_dirs = skip_dirs
        self.duplicate_threshold = duplicate_threshold
        self.min_duplicate_stmts = min_duplicate_stmts

    def scan(self, root: str | Path) -> UnhollowReport:
        t0 = time.perf_counter()
        root_path = Path(root).resolve()
        py_files = _iter_python_files(root_path, self.skip_dirs)

        module_by_file: dict[str, str] = {}
        file_by_module: dict[str, str] = {}
        trees: dict[str, ast.Module] = {}
        rel_paths: dict[str, Path] = {}

        for py_file in py_files:
            rel = py_file.relative_to(root_path)
            rel_posix = rel.as_posix()
            try:
                source = py_file.read_text(encoding="utf-8")
                tree = ast.parse(source, filename=rel_posix)
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue
            mod_name = _path_to_module(rel)
            rel_paths[rel_posix] = rel
            trees[rel_posix] = tree
            module_by_file[rel_posix] = mod_name
            if mod_name:
                file_by_module[mod_name] = rel_posix

        incoming_callers: dict[str, set[str]] = defaultdict(set)
        hollow_stubs: list[HollowStubFinding] = []
        func_sigs: list[_FuncSignature] = []

        for rel_posix, tree in trees.items():
            cur_mod = module_by_file[rel_posix]
            # 1. Collect imports for caller graph
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self._record_import(alias.name, rel_posix, file_by_module, incoming_callers)
                elif isinstance(node, ast.ImportFrom):
                    target = _resolve_relative_module(cur_mod, node.level, node.module)
                    self._record_import(target, rel_posix, file_by_module, incoming_callers)
                    for alias in node.names:
                        if alias.name != "*":
                            sub_target = f"{target}.{alias.name}" if target else alias.name
                            self._record_import(
                                sub_target, rel_posix, file_by_module, incoming_callers
                            )

            # 2. Collect hollow stubs and function structural signatures
            self._inspect_module_functions(rel_posix, tree, hollow_stubs, func_sigs)

        # 3. Zero-caller modules
        zero_caller_modules: list[ZeroCallerModuleFinding] = []
        for rel_posix, tree in sorted(trees.items()):
            mod_name = module_by_file[rel_posix]
            if not mod_name:
                continue
            if _is_entrypoint_file(rel_paths[rel_posix], tree):
                continue
            callers = incoming_callers.get(rel_posix, set()) - {rel_posix}
            if not callers:
                zero_caller_modules.append(
                    ZeroCallerModuleFinding(
                        file_path=rel_posix,
                        module_name=mod_name,
                    )
                )

        # 4. Near-duplicate implementations
        duplicates = self._find_duplicates(func_sigs)

        # 5. Antagonistic rip/unify plan
        plan = self._build_rip_unify_plan(hollow_stubs, zero_caller_modules, duplicates)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return UnhollowReport(
            root=str(root_path),
            scanned_files=len(trees),
            elapsed_ms=elapsed_ms,
            hollow_stubs=hollow_stubs,
            zero_caller_modules=zero_caller_modules,
            duplicate_implementations=duplicates,
            rip_unify_plan=plan,
        )

    @staticmethod
    def _record_import(
        imported: str,
        caller_file: str,
        file_by_module: dict[str, str],
        incoming_callers: dict[str, set[str]],
    ) -> None:
        if not imported:
            return
        if imported in file_by_module:
            incoming_callers[file_by_module[imported]].add(caller_file)
            return
        # Match suffix for non-package root scans (e.g., `import helper` matching `pkg.helper`)
        parts = imported.split(".")
        for i in range(1, len(parts)):
            prefix = ".".join(parts[:-i])
            if prefix in file_by_module:
                incoming_callers[file_by_module[prefix]].add(caller_file)
                return

    def _inspect_module_functions(
        self,
        rel_posix: str,
        tree: ast.Module,
        hollow_stubs: list[HollowStubFinding],
        func_sigs: list[_FuncSignature],
    ) -> None:
        def _visit_func(
            fn: ast.FunctionDef | ast.AsyncFunctionDef,
            prefix: str,
            in_protocol: bool,
        ) -> None:
            symbol = f"{prefix}.{fn.name}" if prefix else fn.name
            if not in_protocol and not _has_exempt_decorator(fn):
                reason = _classify_hollow_body(fn.body)
                if reason is not None and not (
                    fn.name.startswith("__")
                    and fn.name.endswith("__")
                    and reason != "not_implemented_stub"
                ):
                    hollow_stubs.append(
                        HollowStubFinding(
                            file_path=rel_posix,
                            symbol=symbol,
                            lineno=fn.lineno,
                            reason=reason,
                        )
                    )

            effective_stmts = _strip_docstring(fn.body)
            if len(effective_stmts) >= self.min_duplicate_stmts:
                tokens = _structural_tokens(fn)
                shingles = _shingles(tokens, k=3)
                fp = hashlib.sha256("|".join(tokens).encode("utf-8")).hexdigest()[:16]
                func_sigs.append(
                    _FuncSignature(
                        file_path=rel_posix,
                        symbol=symbol,
                        lineno=fn.lineno,
                        tokens=tokens,
                        shingles=shingles,
                        fingerprint=fp,
                    )
                )

        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _visit_func(stmt, "", False)
            elif isinstance(stmt, ast.ClassDef):
                proto = _is_protocol_class(stmt)
                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _visit_func(item, stmt.name, proto)

    def _find_duplicates(self, func_sigs: list[_FuncSignature]) -> list[DuplicateImplFinding]:
        duplicates: list[DuplicateImplFinding] = []
        n = len(func_sigs)
        for i in range(n):
            left = func_sigs[i]
            for j in range(i + 1, n):
                right = func_sigs[j]
                if left.file_path == right.file_path and left.symbol == right.symbol:
                    continue
                if left.fingerprint == right.fingerprint:
                    sim = 1.0
                else:
                    sim = _jaccard(left.shingles, right.shingles)
                if sim >= self.duplicate_threshold:
                    duplicates.append(
                        DuplicateImplFinding(
                            left_file=left.file_path,
                            left_symbol=left.symbol,
                            left_lineno=left.lineno,
                            right_file=right.file_path,
                            right_symbol=right.symbol,
                            right_lineno=right.lineno,
                            similarity=sim,
                            fingerprint=left.fingerprint,
                        )
                    )
        duplicates.sort(
            key=lambda d: (-d.similarity, d.left_file, d.left_symbol, d.right_file, d.right_symbol)
        )
        return duplicates

    @staticmethod
    def _build_rip_unify_plan(
        hollow_stubs: list[HollowStubFinding],
        zero_caller_modules: list[ZeroCallerModuleFinding],
        duplicates: list[DuplicateImplFinding],
    ) -> list[RipUnifyAction]:
        actions: list[RipUnifyAction] = []
        for mod in zero_caller_modules:
            actions.append(
                RipUnifyAction(
                    action_kind="RIP_SHELFWARE",
                    target_files=(mod.file_path,),
                    symbols=(mod.module_name,),
                    rationale=f"Module '{mod.module_name}' has zero incoming callers; wire into a live organ or delete.",
                    priority=10,
                )
            )
        for stub in hollow_stubs:
            actions.append(
                RipUnifyAction(
                    action_kind="UNHOLLOW_STUB",
                    target_files=(stub.file_path,),
                    symbols=(stub.symbol,),
                    rationale=f"Symbol '{stub.symbol}' at line {stub.lineno} is a hollow stub ({stub.reason}); implement or remove.",
                    priority=20,
                )
            )
        for dup in duplicates:
            files = tuple(sorted({dup.left_file, dup.right_file}))
            actions.append(
                RipUnifyAction(
                    action_kind="UNIFY_DUPLICATE",
                    target_files=files,
                    symbols=(dup.left_symbol, dup.right_symbol),
                    rationale=(
                        f"Near-duplicate implementations ({dup.similarity:.2f} AST similarity) "
                        f"across {dup.left_symbol} and {dup.right_symbol}; unify into single SSOT."
                    ),
                    priority=30,
                )
            )
        actions.sort(key=lambda a: (a.priority, a.target_files, a.symbols))
        return actions


def scan_unhollow(
    root: str | Path,
    *,
    skip_dirs: frozenset[str] = DEFAULT_SKIP_DIRS,
    duplicate_threshold: float = 0.85,
    min_duplicate_stmts: int = 3,
) -> UnhollowReport:
    """Convenience entrypoint for running an unhollow scan."""
    engine = UnhollowEngine(
        skip_dirs=skip_dirs,
        duplicate_threshold=duplicate_threshold,
        min_duplicate_stmts=min_duplicate_stmts,
    )
    return engine.scan(root)
