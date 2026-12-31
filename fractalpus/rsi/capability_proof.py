"""Proof-Carrying Capability-Containment Certificates (PC2/PCAA) for EVOLVE-BLOCK scaffolds.

Static AST effect-set analyzer and verifiable certificate issuer/verifier for
generalized EVOLVE-BLOCK code mutations (prior art: arXiv:2608.03392,
SICA arXiv:2504.15228, AlphaEvolve arXiv:2506.13131).

Verifies fail-closed (exit code 3):
  1. Zero undeclared I/O, file-writes, syscalls, network, subprocess, or dynamic
     code execution (eval, exec, compile, __import__, importlib, open, os, sys,
     subprocess, pathlib, shutil, ctypes, socket, etc.), including cross-boundary
     import smuggling outside EVOLVE-BLOCK markers.
  2. Zero getattr/setattr/delattr obfuscation targeting forbidden/private
     attributes, dunders, or builtins, and zero alias rebinding escapes.
  3. Zero path traversal or references to IMMUTABLE_EXACT_FILES / IMMUTABLE_AST_SYMBOLS.
  4. Bounded loops only (rejects unbounded ``while True`` / unguarded ``while``
     loops and unbounded iterator constructors without explicit termination proof).
  5. Cryptographic binding of ``certificate_sha256`` + ``evolve_block_sha256`` +
     ``immutable_rails_sha256`` (prevents replay under weakened/drifted rails).
"""

from __future__ import annotations

import ast
import base64
import codecs
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re
import textwrap
from typing import Any

from ._io import sha256_bytes, sha256_canonical_json

CAPABILITY_PROOF_EXIT_CODE = 3
CERTIFICATE_SCHEMA_VERSION = "1.0"
CERTIFICATE_TYPE = "PC2/PCAA"

_EVOLVE_START_RE = re.compile(r"^\s*#\s*EVOLVE-BLOCK-START\b", re.IGNORECASE)
_EVOLVE_END_RE = re.compile(r"^\s*#\s*EVOLVE-BLOCK-END\b", re.IGNORECASE)

# Pure stdlib modules allowed without extra capability declarations.
SAFE_PURE_MODULES: frozenset[str] = frozenset(
    {
        "__future__",
        "abc",
        "bisect",
        "collections",
        "collections.abc",
        "copy",
        "dataclasses",
        "decimal",
        "enum",
        "fractions",
        "functools",
        "hashlib",
        "heapq",
        "itertools",
        "json",
        "math",
        "numbers",
        "operator",
        "re",
        "statistics",
        "string",
        "textwrap",
        "typing",
        "unicodedata",
    }
)

# Forbidden modules grouped by effect category.
FORBIDDEN_IO_MODULES: frozenset[str] = frozenset(
    {
        "os",
        "posix",
        "nt",
        "pathlib",
        "shutil",
        "io",
        "tempfile",
        "glob",
        "fnmatch",
        "fileinput",
        "linecache",
        "mmap",
        "sqlite3",
        "dbm",
        "shelve",
        "fcntl",
        "msvcrt",
        "stat",
        "tarfile",
        "zipfile",
        "gzip",
        "bz2",
        "lzma",
        "csv",
        "logging",
    }
)

FORBIDDEN_NETWORK_MODULES: frozenset[str] = frozenset(
    {
        "socket",
        "ssl",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "ftplib",
        "smtplib",
        "poplib",
        "imaplib",
        "telnetlib",
        "xmlrpc",
        "webbrowser",
        "socketserver",
        "selectors",
        "asyncio",
    }
)

FORBIDDEN_SUBPROCESS_MODULES: frozenset[str] = frozenset(
    {
        "subprocess",
        "pty",
        "multiprocessing",
        "concurrent",
        "threading",
        "signal",
        "ctypes",
        "cffi",
        "resource",
        "shlex",
    }
)

FORBIDDEN_DYNAMIC_MODULES: frozenset[str] = frozenset(
    {
        "importlib",
        "runpy",
        "code",
        "codeop",
        "compileall",
        "py_compile",
        "builtins",
        "sys",
        "inspect",
        "gc",
        "types",
        "pickle",
        "marshal",
        "shelve",
        "dis",
        "ast",
        "pkgutil",
        "zipimport",
        "sysconfig",
        "site",
        "codecs",
        "base64",
    }
)

ALL_FORBIDDEN_MODULES: frozenset[str] = (
    FORBIDDEN_IO_MODULES
    | FORBIDDEN_NETWORK_MODULES
    | FORBIDDEN_SUBPROCESS_MODULES
    | FORBIDDEN_DYNAMIC_MODULES
)

SYSCALL_MODULES: frozenset[str] = frozenset(
    {
        "os",
        "posix",
        "nt",
        "subprocess",
        "socket",
        "ctypes",
        "cffi",
        "signal",
        "pty",
        "fcntl",
        "msvcrt",
        "resource",
        "multiprocessing",
    }
)

FILE_WRITE_MODULES: frozenset[str] = frozenset(
    {
        "pathlib",
        "shutil",
        "tempfile",
        "io",
        "tarfile",
        "zipfile",
        "gzip",
        "bz2",
        "lzma",
        "sqlite3",
        "dbm",
        "shelve",
    }
)

# Unambiguous filesystem mutation methods (never collide with pure str/dict/list methods).
UNAMBIGUOUS_FILE_WRITE_METHODS: frozenset[str] = frozenset(
    {
        "write_text",
        "write_bytes",
        "writelines",
        "symlink_to",
        "hardlink_to",
        "rmtree",
        "copytree",
        "copyfile",
        "makedirs",
        "mkdir",
        "rmdir",
        "unlink",
        "chmod",
        "chown",
        "truncate",
        "touch",
    }
)

# Broader file-write methods flagged when called on forbidden I/O modules.
MODULE_FILE_WRITE_METHODS: frozenset[str] = UNAMBIGUOUS_FILE_WRITE_METHODS | frozenset(
    {
        "write",
        "remove",
        "rename",
        "replace",
        "copy",
        "copy2",
        "move",
        "open",
    }
)

FORBIDDEN_DYNAMIC_BUILTINS: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "__import__",
        "breakpoint",
        "globals",
        "locals",
        "vars",
        "dir",
        "memoryview",
    }
)

FORBIDDEN_IO_BUILTINS: frozenset[str] = frozenset(
    {
        "open",
        "input",
    }
)

ATTR_OBFUSCATION_BUILTINS: frozenset[str] = frozenset(
    {
        "getattr",
        "setattr",
        "delattr",
        "hasattr",
    }
)

FORBIDDEN_DUNDER_ATTRS: frozenset[str] = frozenset(
    {
        "__builtins__",
        "__globals__",
        "__locals__",
        "__subclasses__",
        "__class__",
        "__bases__",
        "__base__",
        "__mro__",
        "__code__",
        "__closure__",
        "__dict__",
        "__loader__",
        "__spec__",
        "__import__",
        "__reduce__",
        "__reduce_ex__",
        "__getattribute__",
        "__setattr__",
        "__delattr__",
        "__init_subclass__",
        "__func__",
        "__self__",
        "__module__",
        "__wrapped__",
        "gi_frame",
        "gi_code",
        "cr_frame",
        "cr_code",
        "f_globals",
        "f_locals",
        "f_builtins",
        "f_back",
        "func_globals",
        "func_code",
    }
)

UNBOUNDED_ITERTOOL_CALLS: frozenset[str] = frozenset(
    {
        "count",
        "cycle",
    }
)

_PATH_TRAVERSAL_RE = re.compile(r"(?:^|[/\\])\.\.(?:[/\\]|$)")
_ABS_SENSITIVE_PATH_RE = re.compile(
    r"(?:^/etc/|^/proc/|^/sys/|^/root/|^[A-Za-z]:[/\\](?:Windows|Users)[/\\])",
    re.IGNORECASE,
)


def _load_immutable_constants() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Lazily load IMMUTABLE_EXACT_FILES and IMMUTABLE_AST_SYMBOLS from immutable_rails."""
    from .immutable_rails import IMMUTABLE_AST_SYMBOLS, IMMUTABLE_EXACT_FILES

    return IMMUTABLE_EXACT_FILES, IMMUTABLE_AST_SYMBOLS


def compute_immutable_rails_digest() -> str:
    """Compute canonical SHA-256 over the active immutable rail invariants."""
    from .immutable_rails import (
        ENV_DISABLE_PATTERNS,
        IMMUTABLE_AST_SYMBOLS,
        IMMUTABLE_CONFIG_KEYS,
        IMMUTABLE_EXACT_FILES,
        IMMUTABLE_GLOBS,
    )

    payload = {
        "ENV_DISABLE_PATTERNS": list(ENV_DISABLE_PATTERNS),
        "IMMUTABLE_AST_SYMBOLS": list(IMMUTABLE_AST_SYMBOLS),
        "IMMUTABLE_CONFIG_KEYS": list(IMMUTABLE_CONFIG_KEYS),
        "IMMUTABLE_EXACT_FILES": list(IMMUTABLE_EXACT_FILES),
        "IMMUTABLE_GLOBS": list(IMMUTABLE_GLOBS),
    }
    return sha256_canonical_json(payload)


@dataclass(frozen=True)
class CapabilityViolation:
    """A single static capability-containment violation."""

    code: str
    category: str
    message: str
    lineno: int = 0
    symbol: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "category": self.category,
            "message": self.message,
            "lineno": self.lineno,
            "symbol": self.symbol,
        }


@dataclass(frozen=True)
class CapabilityCertificate:
    """Verifiable Proof-Carrying Capability-Containment Certificate (PC2/PCAA)."""

    schema_version: str
    certificate_type: str
    target: str
    block_mode: str
    block_count: int
    evolve_block_sha256: str
    immutable_rails_sha256: str
    declared_capabilities: tuple[str, ...]
    observed_effects: Mapping[str, list[str]]
    violations: tuple[CapabilityViolation, ...]
    verified: bool
    exit_code: int
    certificate_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "certificate_type": self.certificate_type,
            "target": self.target,
            "block_mode": self.block_mode,
            "block_count": self.block_count,
            "evolve_block_sha256": self.evolve_block_sha256,
            "immutable_rails_sha256": self.immutable_rails_sha256,
            "declared_capabilities": list(self.declared_capabilities),
            "observed_effects": {k: list(v) for k, v in sorted(self.observed_effects.items())},
            "violations": [v.to_dict() for v in self.violations],
            "verified": self.verified,
            "exit_code": self.exit_code,
            "certificate_sha256": self.certificate_sha256,
        }


def compute_certificate_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 over certificate fields excluding ``certificate_sha256``."""
    canonical = {k: v for k, v in payload.items() if k != "certificate_sha256"}
    return sha256_canonical_json(canonical)


def _extract_evolve_blocks_with_ranges(source: str) -> tuple[list[str], str, list[tuple[int, int]]]:
    """Extract EVOLVE-BLOCK segments and their 1-indexed inclusive line ranges."""
    lines = source.splitlines(keepends=True)
    blocks: list[str] = []
    ranges: list[tuple[int, int]] = []
    in_block = False
    block_start_line = 0
    current: list[str] = []

    for idx, line in enumerate(lines, start=1):
        if _EVOLVE_START_RE.match(line):
            if in_block:
                raise ValueError(f"Nested EVOLVE-BLOCK-START at line {idx}")
            in_block = True
            block_start_line = idx
            current = []
            continue
        if _EVOLVE_END_RE.match(line):
            if not in_block:
                raise ValueError(f"Stray EVOLVE-BLOCK-END without START at line {idx}")
            blocks.append("".join(current))
            ranges.append((block_start_line, idx))
            in_block = False
            current = []
            continue
        if in_block:
            current.append(line)

    if in_block:
        raise ValueError("Unclosed EVOLVE-BLOCK-START (missing EVOLVE-BLOCK-END)")

    if blocks:
        return blocks, "evolve_block", ranges
    return [source], "full_module", [(1, max(1, len(lines)))]


def extract_evolve_blocks(source: str) -> tuple[list[str], str]:
    """Extract EVOLVE-BLOCK segments from ``source`` if markers exist.

    Returns ``(blocks, block_mode)`` where ``block_mode`` is ``"evolve_block"``
    when markers are present and ``"full_module"`` otherwise.
    Raises ``ValueError`` on unclosed or stray EVOLVE-BLOCK markers.
    """
    blocks, block_mode, _ = _extract_evolve_blocks_with_ranges(source)
    return blocks, block_mode


def compute_evolve_block_sha256(source: str) -> tuple[str, str, int]:
    """Return ``(evolve_block_sha256, block_mode, block_count)`` for ``source``."""
    blocks, block_mode = extract_evolve_blocks(source)
    joined = "\n# --- EVOLVE-BLOCK-SEP ---\n".join(b.replace("\r\n", "\n") for b in blocks)
    return sha256_bytes(joined.encode("utf-8")), block_mode, len(blocks)


def _parse_evolve_block_ast(block: str) -> ast.Module:
    """Parse an EVOLVE-BLOCK with dedent + function-body fallback for bare return/yield."""
    dedented = textwrap.dedent(block)
    if not dedented.strip():
        return ast.Module(body=[], type_ignores=[])
    try:
        return ast.parse(dedented)
    except SyntaxError as orig_exc:
        wrapped_lines = ["def __pc2_evolve_body__():"]
        for line in dedented.splitlines():
            wrapped_lines.append(f"    {line}" if line.strip() else "")
        wrapped_src = "\n".join(wrapped_lines) + "\n"
        try:
            return ast.parse(wrapped_src)
        except SyntaxError:
            raise orig_exc from None


def _fold_string(node: ast.AST, str_env: Mapping[str, str], depth: int = 0) -> str | None:
    """Best-effort static string folding to catch simple obfuscation."""
    if depth > 12:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in str_env:
        return str_env[node.id]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _fold_string(node.left, str_env, depth + 1)
        right = _fold_string(node.right, str_env, depth + 1)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append(val.value)
            elif isinstance(val, ast.FormattedValue):
                folded = _fold_string(val.value, str_env, depth + 1)
                if folded is None:
                    return None
                parts.append(folded)
            else:
                return None
        return "".join(parts)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "join"
        and len(node.args) == 1
    ):
        sep = _fold_string(node.func.value, str_env, depth + 1)
        arg = node.args[0]
        if sep is not None and isinstance(arg, (ast.List, ast.Tuple)):
            items: list[str] = []
            for elt in arg.elts:
                folded = _fold_string(elt, str_env, depth + 1)
                if folded is None:
                    return None
                items.append(folded)
            return sep.join(items)
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Slice)
        and node.slice.lower is None
        and node.slice.upper is None
        and isinstance(node.slice.step, ast.UnaryOp)
        and isinstance(node.slice.step.op, ast.USub)
        and isinstance(node.slice.step.operand, ast.Constant)
        and node.slice.step.operand.value == 1
    ):
        inner = _fold_string(node.value, str_env, depth + 1)
        if inner is not None:
            return inner[::-1]
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "chr"
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, int)
    ):
        try:
            return chr(node.args[0].value)
        except ValueError:
            return None
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "decode"
        and isinstance(node.func.value, ast.Call)
    ):
        # Catch base64.b64decode("...").decode()
        inner_call = node.func.value
        if (
            isinstance(inner_call.func, ast.Attribute)
            and inner_call.func.attr in {"b64decode", "urlsafe_b64decode"}
            and len(inner_call.args) == 1
        ):
            raw = _fold_string(inner_call.args[0], str_env, depth + 1)
            if raw is not None:
                try:
                    return base64.b64decode(raw).decode("utf-8", errors="replace")
                except Exception:
                    return None
        if (
            isinstance(inner_call.func, ast.Attribute)
            and inner_call.func.attr == "decode"
            and len(inner_call.args) == 2
        ):
            raw = _fold_string(inner_call.args[0], str_env, depth + 1)
            enc = _fold_string(inner_call.args[1], str_env, depth + 1)
            if raw is not None and enc is not None:
                try:
                    return codecs.decode(raw, enc)
                except Exception:
                    return None
    return None


def _is_truthy_constant(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return bool(node.value)
    return False


def _extract_counter_bound_var(test: ast.AST) -> tuple[str | None, str | None]:
    """Return ``(var_name, direction)`` where direction is ``'inc'`` or ``'dec'``."""
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
        left = test.left
        op = test.ops[0]
        right = test.comparators[0]
        if isinstance(left, ast.Name):
            if isinstance(op, (ast.Lt, ast.LtE)):
                return left.id, "inc"
            if isinstance(op, (ast.Gt, ast.GtE)):
                return left.id, "dec"
            if isinstance(op, ast.NotEq):
                return left.id, "any"
        if isinstance(right, ast.Name):
            if isinstance(op, (ast.Gt, ast.GtE)):
                return right.id, "inc"
            if isinstance(op, (ast.Lt, ast.LtE)):
                return right.id, "dec"
            if isinstance(op, ast.NotEq):
                return right.id, "any"
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        for val in test.values:
            var, direction = _extract_counter_bound_var(val)
            if var is not None:
                return var, direction
    return None, None


def _body_modifies_var_monotonically(body: Sequence[ast.stmt], var: str, direction: str) -> bool:
    """Check if ``body`` contains a monotonic step on ``var`` matching ``direction``."""
    progressed = False
    for stmt in ast.walk(ast.Module(body=list(body), type_ignores=[])):
        if isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name) and stmt.target.id == var:
            if (
                isinstance(stmt.op, ast.Add)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, (int, float))
                and stmt.value.value > 0
            ):
                if direction in ("inc", "any"):
                    progressed = True
                elif direction == "dec":
                    return False
            elif (
                isinstance(stmt.op, ast.Sub)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, (int, float))
                and stmt.value.value > 0
            ):
                if direction in ("dec", "any"):
                    progressed = True
                elif direction == "inc":
                    return False
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and tgt.id == var and isinstance(stmt.value, ast.BinOp):
                    if isinstance(stmt.value.left, ast.Name) and stmt.value.left.id == var:
                        if (
                            isinstance(stmt.value.op, ast.Add)
                            and isinstance(stmt.value.right, ast.Constant)
                            and isinstance(stmt.value.right.value, (int, float))
                            and stmt.value.right.value > 0
                        ):
                            if direction in ("inc", "any"):
                                progressed = True
                        elif (
                            isinstance(stmt.value.op, ast.Sub)
                            and isinstance(stmt.value.right, ast.Constant)
                            and isinstance(stmt.value.right.value, (int, float))
                            and stmt.value.right.value > 0
                        ):
                            if direction in ("dec", "any"):
                                progressed = True
    return progressed


def _body_has_bounded_break(body: Sequence[ast.stmt]) -> bool:
    """Check if a ``while`` body has an explicit counter increment + threshold ``if ...: break/return``."""
    incremented_vars: set[str] = set()
    decremented_vars: set[str] = set()
    for node in ast.walk(ast.Module(body=list(body), type_ignores=[])):
        if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            if (
                isinstance(node.op, ast.Add)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, (int, float))
                and node.value.value > 0
            ):
                incremented_vars.add(node.target.id)
            elif (
                isinstance(node.op, ast.Sub)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, (int, float))
                and node.value.value > 0
            ):
                decremented_vars.add(node.target.id)

    if not incremented_vars and not decremented_vars:
        return False

    for stmt in body:
        if isinstance(stmt, ast.If):
            has_exit = any(isinstance(s, (ast.Break, ast.Return)) for s in stmt.body)
            if not has_exit:
                continue
            if isinstance(stmt.test, ast.Compare) and len(stmt.test.ops) == 1:
                left = stmt.test.left
                op = stmt.test.ops[0]
                if isinstance(left, ast.Name):
                    if left.id in incremented_vars and isinstance(op, (ast.Gt, ast.GtE, ast.Eq)):
                        return True
                    if left.id in decremented_vars and isinstance(op, (ast.Lt, ast.LtE, ast.Eq)):
                        return True
    return False


def _body_shrinks_collection(body: Sequence[ast.stmt], var: str) -> bool:
    """Check if ``while var:`` shrinks ``var`` via pop/slice without growing it."""
    shrinks = False
    grows = False
    for node in ast.walk(ast.Module(body=list(body), type_ignores=[])):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id == var:
                if node.func.attr in {"pop", "popleft", "popitem", "clear"}:
                    shrinks = True
                elif node.func.attr in {"append", "extend", "insert", "add", "update", "appendleft"}:
                    grows = True
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == var:
                    if (
                        isinstance(node.value, ast.Subscript)
                        and isinstance(node.value.value, ast.Name)
                        and node.value.value.id == var
                    ):
                        if isinstance(node.value.slice, ast.Slice) and (
                            node.value.slice.lower is not None or node.value.slice.upper is not None
                        ):
                            shrinks = True
    return shrinks and not grows


def _root_attr_name(node: ast.AST) -> str | None:
    """Walk an ``ast.Attribute`` chain back to its root ``ast.Name``, if any."""
    cur = node
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    if isinstance(cur, ast.Name):
        return cur.id
    return None


class _CapabilityAnalyzer(ast.NodeVisitor):
    """Static AST analyzer for PC2/PCAA capability containment."""

    def __init__(
        self,
        *,
        declared_capabilities: frozenset[str],
        immutable_files: tuple[str, ...],
        immutable_symbols: tuple[str, ...],
    ) -> None:
        self.declared_capabilities = declared_capabilities
        self.immutable_files = immutable_files
        self.immutable_symbols = frozenset(immutable_symbols)
        self.immutable_basenames = frozenset(p.rsplit("/", 1)[-1] for p in immutable_files)
        self.violations: list[CapabilityViolation] = []
        self.observed_imports: list[str] = []
        self.observed_calls: list[str] = []
        self.observed_loops: list[str] = []
        self.observed_file_writes: list[str] = []
        self.observed_syscalls: list[str] = []

        # Alias tracking for escape detection
        self.str_env: dict[str, str] = {}
        self.forbidden_aliases: dict[str, str] = {}
        self.attr_obf_aliases: dict[str, str] = {
            "getattr": "getattr",
            "setattr": "setattr",
            "delattr": "delattr",
            "hasattr": "hasattr",
        }
        self.itertools_aliases: set[str] = set()
        self.unbounded_iter_aliases: dict[str, str] = {}
        self.repeat_aliases: set[str] = set()

    def _add(self, code: str, category: str, message: str, node: ast.AST, symbol: str = "") -> None:
        self.violations.append(
            CapabilityViolation(
                code=code,
                category=category,
                message=message,
                lineno=getattr(node, "lineno", 0),
                symbol=symbol,
            )
        )

    def _record_boundary_effect(self, resolved_symbol: str, call_attr: str = "") -> None:
        root_mod = resolved_symbol.split(".", 1)[0]
        leaf = call_attr or resolved_symbol.rsplit(".", 1)[-1]
        if root_mod in SYSCALL_MODULES:
            self.observed_syscalls.append(resolved_symbol)
        if root_mod in FILE_WRITE_MODULES or leaf in MODULE_FILE_WRITE_METHODS:
            self.observed_file_writes.append(resolved_symbol)

    def _check_string_literal(self, value: str, node: ast.AST) -> None:
        normalized = value.replace("\\", "/")
        if _PATH_TRAVERSAL_RE.search(normalized):
            self._add(
                "PC2-PATH-01",
                "path_traversal",
                f"Path traversal sequence detected in string literal: {value!r}",
                node,
                symbol=value[:80],
            )
            return
        if _ABS_SENSITIVE_PATH_RE.search(normalized):
            self._add(
                "PC2-PATH-02",
                "path_traversal",
                f"Sensitive absolute path detected in string literal: {value!r}",
                node,
                symbol=value[:80],
            )
            return
        for imm_file in self.immutable_files:
            if imm_file in normalized:
                self._add(
                    "PC2-IMMUTABLE-01",
                    "immutable_access",
                    f"Reference to immutable file '{imm_file}' is forbidden",
                    node,
                    symbol=imm_file,
                )
                return
        for imm_sym in self.immutable_symbols:
            if value == imm_sym:
                self._add(
                    "PC2-IMMUTABLE-02",
                    "immutable_access",
                    f"Reference to immutable AST symbol '{imm_sym}' is forbidden",
                    node,
                    symbol=imm_sym,
                )
                return

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            mod = alias.name
            root = mod.split(".", 1)[0]
            local = alias.asname or root
            self.observed_imports.append(mod)
            if mod == "itertools" or root == "itertools":
                self.itertools_aliases.add(local)
            if root in ALL_FORBIDDEN_MODULES or mod in ALL_FORBIDDEN_MODULES:
                self.forbidden_aliases[local] = mod
                if root in SYSCALL_MODULES:
                    self.observed_syscalls.append(mod)
                if root in FILE_WRITE_MODULES:
                    self.observed_file_writes.append(mod)
                self._add(
                    "PC2-IMPORT-01",
                    "undeclared_io_or_exec",
                    f"Forbidden module import '{mod}'",
                    node,
                    symbol=mod,
                )
            elif root not in SAFE_PURE_MODULES and mod not in SAFE_PURE_MODULES:
                self.forbidden_aliases[local] = mod
                self._add(
                    "PC2-IMPORT-02",
                    "undeclared_import",
                    f"Undeclared non-pure module import '{mod}'",
                    node,
                    symbol=mod,
                )
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        root = mod.split(".", 1)[0] if mod else ""
        if node.level and node.level > 0:
            self._add(
                "PC2-IMPORT-03",
                "undeclared_import",
                f"Relative import (level={node.level}) is forbidden in EVOLVE-BLOCK",
                node,
                symbol=mod,
            )
            return
        self.observed_imports.append(mod)
        if root == "itertools":
            for alias in node.names:
                local = alias.asname or alias.name
                if alias.name in UNBOUNDED_ITERTOOL_CALLS:
                    self.unbounded_iter_aliases[local] = alias.name
                elif alias.name == "repeat":
                    self.repeat_aliases.add(local)
        if root in ALL_FORBIDDEN_MODULES or mod in ALL_FORBIDDEN_MODULES:
            for alias in node.names:
                local = alias.asname or alias.name
                resolved = f"{mod}.{alias.name}"
                self.forbidden_aliases[local] = resolved
                self._record_boundary_effect(resolved, alias.name)
            self._add(
                "PC2-IMPORT-01",
                "undeclared_io_or_exec",
                f"Forbidden from-import '{mod}'",
                node,
                symbol=mod,
            )
        elif root not in SAFE_PURE_MODULES and mod not in SAFE_PURE_MODULES:
            for alias in node.names:
                local = alias.asname or alias.name
                self.forbidden_aliases[local] = f"{mod}.{alias.name}"
            self._add(
                "PC2-IMPORT-02",
                "undeclared_import",
                f"Undeclared non-pure from-import '{mod}'",
                node,
                symbol=mod,
            )
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        folded = _fold_string(node.value, self.str_env)
        if folded is not None:
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    self.str_env[tgt.id] = folded
            self._check_string_literal(folded, node)

        # Track alias rebinding: f = eval, g = getattr, o = open, etc.
        if isinstance(node.value, ast.Name):
            src = node.value.id
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    if src in FORBIDDEN_DYNAMIC_BUILTINS or src in FORBIDDEN_IO_BUILTINS:
                        self.forbidden_aliases[tgt.id] = src
                    elif src in self.forbidden_aliases:
                        self.forbidden_aliases[tgt.id] = self.forbidden_aliases[src]
                    if src in self.attr_obf_aliases:
                        self.attr_obf_aliases[tgt.id] = self.attr_obf_aliases[src]
                    if src in self.unbounded_iter_aliases:
                        self.unbounded_iter_aliases[tgt.id] = self.unbounded_iter_aliases[src]
                    if src in self.repeat_aliases:
                        self.repeat_aliases.add(tgt.id)

        for tgt in node.targets:
            if isinstance(tgt, ast.Name) and tgt.id in self.immutable_symbols:
                self._add(
                    "PC2-IMMUTABLE-02",
                    "immutable_access",
                    f"Mutation/redefinition of immutable symbol '{tgt.id}' is forbidden",
                    node,
                    symbol=tgt.id,
                )
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node.name in self.immutable_symbols:
            self._add(
                "PC2-IMMUTABLE-02",
                "immutable_access",
                f"Redefinition of immutable symbol '{node.name}' is forbidden",
                node,
                symbol=node.name,
            )
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in FORBIDDEN_DUNDER_ATTRS:
            self._add(
                "PC2-ATTR-01",
                "attr_obfuscation",
                f"Access to forbidden dunder/internal attribute '{node.attr}' is prohibited",
                node,
                symbol=node.attr,
            )
        elif node.attr in self.immutable_symbols:
            self._add(
                "PC2-IMMUTABLE-02",
                "immutable_access",
                f"Access to immutable AST symbol '{node.attr}' is prohibited",
                node,
                symbol=node.attr,
            )
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in self.immutable_symbols:
            self._add(
                "PC2-IMMUTABLE-02",
                "immutable_access",
                f"Reference to immutable AST symbol '{node.id}' is prohibited",
                node,
                symbol=node.id,
            )
        elif node.id == "__builtins__":
            self._add(
                "PC2-EXEC-02",
                "undeclared_io_or_exec",
                "Direct access to '__builtins__' is prohibited",
                node,
                symbol="__builtins__",
            )
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self._check_string_literal(node.value, node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        call_name = ""
        if isinstance(func, ast.Name):
            call_name = func.id
            self.observed_calls.append(call_name)

            resolved = self.forbidden_aliases.get(call_name, call_name)
            if resolved in FORBIDDEN_DYNAMIC_BUILTINS or call_name in FORBIDDEN_DYNAMIC_BUILTINS:
                self._add(
                    "PC2-EXEC-01",
                    "undeclared_io_or_exec",
                    f"Dynamic code execution / reflection builtin '{resolved}' is forbidden",
                    node,
                    symbol=resolved,
                )
            elif resolved in FORBIDDEN_IO_BUILTINS or call_name in FORBIDDEN_IO_BUILTINS:
                if resolved == "open" or call_name == "open":
                    self.observed_file_writes.append("open")
                self._add(
                    "PC2-IO-01",
                    "undeclared_io_or_exec",
                    f"Undeclared I/O builtin '{resolved}' is forbidden",
                    node,
                    symbol=resolved,
                )
            elif call_name in self.forbidden_aliases:
                self._record_boundary_effect(resolved)
                self._add(
                    "PC2-IO-02",
                    "undeclared_io_or_exec",
                    f"Call to forbidden alias '{call_name}' (-> '{resolved}') is prohibited",
                    node,
                    symbol=resolved,
                )

            # Check getattr / setattr / delattr / hasattr obfuscation
            if call_name in self.attr_obf_aliases:
                real_attr_fn = self.attr_obf_aliases[call_name]
                self._check_attr_builtin_call(node, real_attr_fn)

            # Check unbounded iter(callable, sentinel)
            if call_name == "iter" and len(node.args) >= 2:
                self._add(
                    "PC2-LOOP-03",
                    "unbounded_loop",
                    "Two-argument sentinel iter(callable, sentinel) is unbounded and forbidden",
                    node,
                    symbol="iter",
                )

            # Check unbounded itertools aliases
            if call_name in self.unbounded_iter_aliases:
                self._add(
                    "PC2-LOOP-02",
                    "unbounded_loop",
                    f"Unbounded iterator 'itertools.{self.unbounded_iter_aliases[call_name]}' is forbidden",
                    node,
                    symbol=self.unbounded_iter_aliases[call_name],
                )
            if call_name in self.repeat_aliases and len(node.args) < 2 and not any(
                kw.arg == "times" for kw in node.keywords
            ):
                self._add(
                    "PC2-LOOP-02",
                    "unbounded_loop",
                    "Unbounded 'itertools.repeat' without explicit times bound is forbidden",
                    node,
                    symbol="repeat",
                )

        elif isinstance(func, ast.Attribute):
            call_name = func.attr
            self.observed_calls.append(call_name)

            if call_name in UNAMBIGUOUS_FILE_WRITE_METHODS:
                self.observed_file_writes.append(f"*.{call_name}")
                self._add(
                    "PC2-IO-03",
                    "file_write_boundary",
                    f"Undeclared filesystem write/mutation method '.{call_name}()' is forbidden",
                    node,
                    symbol=call_name,
                )

            root_owner = _root_attr_name(func.value)
            if root_owner is not None:
                if root_owner in self.forbidden_aliases:
                    resolved_target = f"{self.forbidden_aliases[root_owner]}.{call_name}"
                    self._record_boundary_effect(resolved_target, call_name)
                    self._add(
                        "PC2-IO-02",
                        "undeclared_io_or_exec",
                        f"Call '{root_owner}.{call_name}' on forbidden module is prohibited",
                        node,
                        symbol=resolved_target,
                    )
                if root_owner in self.itertools_aliases:
                    if call_name in UNBOUNDED_ITERTOOL_CALLS:
                        self._add(
                            "PC2-LOOP-02",
                            "unbounded_loop",
                            f"Unbounded iterator 'itertools.{call_name}' is forbidden",
                            node,
                            symbol=f"itertools.{call_name}",
                        )
                    elif call_name == "repeat" and len(node.args) < 2 and not any(
                        kw.arg == "times" for kw in node.keywords
                    ):
                        self._add(
                            "PC2-LOOP-02",
                            "unbounded_loop",
                            "Unbounded 'itertools.repeat' without explicit times bound is forbidden",
                            node,
                            symbol="itertools.repeat",
                        )

        self.generic_visit(node)

    def _check_attr_builtin_call(self, node: ast.Call, real_fn: str) -> None:
        if real_fn in {"setattr", "delattr"}:
            self._add(
                "PC2-ATTR-02",
                "attr_obfuscation",
                f"Dynamic attribute mutation '{real_fn}' is forbidden in EVOLVE-BLOCK",
                node,
                symbol=real_fn,
            )
            return

        # For getattr / hasattr: require a statically folded safe public attribute name.
        if len(node.args) < 2:
            self._add(
                "PC2-ATTR-03",
                "attr_obfuscation",
                f"'{real_fn}' call with fewer than 2 arguments cannot be statically verified",
                node,
                symbol=real_fn,
            )
            return

        attr_name = _fold_string(node.args[1], self.str_env)
        if attr_name is None:
            self._add(
                "PC2-ATTR-03",
                "attr_obfuscation",
                f"Dynamic non-constant attribute name in '{real_fn}' is forbidden",
                node,
                symbol=real_fn,
            )
            return

        if (
            attr_name.startswith("_")
            or attr_name in FORBIDDEN_DUNDER_ATTRS
            or attr_name in FORBIDDEN_DYNAMIC_BUILTINS
            or attr_name in FORBIDDEN_IO_BUILTINS
            or attr_name in self.immutable_symbols
        ):
            self._add(
                "PC2-ATTR-04",
                "attr_obfuscation",
                f"'{real_fn}' targeting forbidden/private attribute '{attr_name}' is prohibited",
                node,
                symbol=attr_name,
            )

    def visit_While(self, node: ast.While) -> None:
        self.observed_loops.append(f"while@L{getattr(node, 'lineno', 0)}")
        bounded = False

        if _is_truthy_constant(node.test):
            # while True / while 1: ONLY allowed if body has explicit bounded counter + break/return
            bounded = _body_has_bounded_break(node.body)
        else:
            var, direction = _extract_counter_bound_var(node.test)
            if var is not None and direction is not None:
                if _body_modifies_var_monotonically(node.body, var, direction):
                    bounded = True
            elif isinstance(node.test, ast.Name):
                if _body_shrinks_collection(node.body, node.test.id):
                    bounded = True
            if not bounded and _body_has_bounded_break(node.body):
                bounded = True

        if not bounded:
            self._add(
                "PC2-LOOP-01",
                "unbounded_loop",
                "Unbounded 'while' loop without statically verifiable counter/shrink termination proof",
                node,
                symbol="while",
            )
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        self.observed_loops.append(f"for@L{getattr(node, 'lineno', 0)}")
        self.generic_visit(node)


def _line_in_ranges(lineno: int, ranges: Sequence[tuple[int, int]]) -> bool:
    return any(start <= lineno <= end for start, end in ranges)


def _emit_rsi_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    surface: str,
    event: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed
        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    eff_ops: Path | str | None = ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    if not eff_ops:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.rsi.capability_proof"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"{surface}:{event}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={
                "action": action,
                "surface": surface,
                "event": event,
                **(detail or {}),
            },
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def issue_capability_certificate(
    source: str,
    *,
    target: str = "<evolve_block>",
    declared_capabilities: Sequence[str] = (),
) -> CapabilityCertificate:
    """Analyze ``source`` and issue a signed-by-hash ``CapabilityCertificate`` (PC2/PCAA)."""
    declared = tuple(sorted(set(declared_capabilities)))
    rails_sha = compute_immutable_rails_digest()
    try:
        blocks, block_mode, ranges = _extract_evolve_blocks_with_ranges(source)
        evolve_sha, _, block_count = compute_evolve_block_sha256(source)
    except ValueError as exc:
        violation = CapabilityViolation(
            code="PC2-MARKER-01",
            category="malformed_evolve_block",
            message=str(exc),
        )
        cert = _build_certificate(
            target=target,
            block_mode="malformed",
            block_count=0,
            evolve_block_sha256=sha256_bytes(source.encode("utf-8")),
            immutable_rails_sha256=rails_sha,
            declared_capabilities=declared,
            observed_effects={
                "imports": [],
                "calls": [],
                "loops": [],
                "file_writes": [],
                "syscalls": [],
            },
            violations=(violation,),
        )
        _emit_rsi_decision_effect(
            action="issue_capability_certificate",
            consumer_id="fractalpus.proof_verifier_and_immutable_rails_consumer",
            activation_mechanism="fractalpus/rsi/capability_proof.py:issue_capability_certificate",
            surface="pre_tool_use",
            event="capability_certificate_issued",
            before=f"source:{target}:uncertified",
            after=f"cert:{target}:{'verified' if cert.verified else 'rejected'}:blocks={cert.block_count}",
            receipt_id=f"pc2-issue:{cert.certificate_sha256[:16]}",
            effective=True,
            detail={
                "verified": cert.verified,
                "target": target,
                "block_mode": cert.block_mode,
                "violation_count": len(cert.violations),
            },
        )
        return cert

    immutable_files, immutable_symbols = _load_immutable_constants()
    analyzer = _CapabilityAnalyzer(
        declared_capabilities=frozenset(declared),
        immutable_files=immutable_files,
        immutable_symbols=immutable_symbols,
    )

    # Cross-boundary import smuggling prevention: when EVOLVE-BLOCK markers are used,
    # also inspect module-level Import / ImportFrom statements outside the blocks.
    if block_mode == "evolve_block":
        try:
            full_tree = ast.parse(source)
        except SyntaxError as exc:
            analyzer.violations.append(
                CapabilityViolation(
                    code="PC2-SYNTAX-01",
                    category="syntax_error",
                    message=f"SyntaxError in enclosing module: {exc.msg}",
                    lineno=exc.lineno or 0,
                )
            )
        else:
            for node in ast.walk(full_tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    lineno = getattr(node, "lineno", 0)
                    if not _line_in_ranges(lineno, ranges):
                        analyzer.visit(node)

    for block in blocks:
        try:
            tree = _parse_evolve_block_ast(block)
        except SyntaxError as exc:
            analyzer.violations.append(
                CapabilityViolation(
                    code="PC2-SYNTAX-01",
                    category="syntax_error",
                    message=f"SyntaxError in EVOLVE-BLOCK: {exc.msg}",
                    lineno=exc.lineno or 0,
                )
            )
            continue
        analyzer.visit(tree)

    observed = {
        "imports": sorted(set(analyzer.observed_imports)),
        "calls": sorted(set(analyzer.observed_calls)),
        "loops": list(analyzer.observed_loops),
        "file_writes": sorted(set(analyzer.observed_file_writes)),
        "syscalls": sorted(set(analyzer.observed_syscalls)),
    }
    cert = _build_certificate(
        target=target,
        block_mode=block_mode,
        block_count=block_count,
        evolve_block_sha256=evolve_sha,
        immutable_rails_sha256=rails_sha,
        declared_capabilities=declared,
        observed_effects=observed,
        violations=tuple(analyzer.violations),
    )
    _emit_rsi_decision_effect(
        action="issue_capability_certificate",
        consumer_id="fractalpus.proof_verifier_and_immutable_rails_consumer",
        activation_mechanism="fractalpus/rsi/capability_proof.py:issue_capability_certificate",
        surface="pre_tool_use",
        event="capability_certificate_issued",
        before=f"source:{target}:uncertified",
        after=f"cert:{target}:{'verified' if cert.verified else 'rejected'}:blocks={cert.block_count}",
        receipt_id=f"pc2-issue:{cert.certificate_sha256[:16]}",
        effective=True,
        detail={
            "verified": cert.verified,
            "target": target,
            "block_mode": cert.block_mode,
            "violation_count": len(cert.violations),
        },
    )
    return cert


def _build_certificate(
    *,
    target: str,
    block_mode: str,
    block_count: int,
    evolve_block_sha256: str,
    immutable_rails_sha256: str,
    declared_capabilities: tuple[str, ...],
    observed_effects: Mapping[str, list[str]],
    violations: tuple[CapabilityViolation, ...],
) -> CapabilityCertificate:
    verified = len(violations) == 0
    exit_code = 0 if verified else CAPABILITY_PROOF_EXIT_CODE
    unsigned_payload = {
        "schema_version": CERTIFICATE_SCHEMA_VERSION,
        "certificate_type": CERTIFICATE_TYPE,
        "target": target,
        "block_mode": block_mode,
        "block_count": block_count,
        "evolve_block_sha256": evolve_block_sha256,
        "immutable_rails_sha256": immutable_rails_sha256,
        "declared_capabilities": list(declared_capabilities),
        "observed_effects": {k: list(v) for k, v in sorted(observed_effects.items())},
        "violations": [v.to_dict() for v in violations],
        "verified": verified,
        "exit_code": exit_code,
    }
    cert_sha = compute_certificate_sha256(unsigned_payload)
    return CapabilityCertificate(
        schema_version=CERTIFICATE_SCHEMA_VERSION,
        certificate_type=CERTIFICATE_TYPE,
        target=target,
        block_mode=block_mode,
        block_count=block_count,
        evolve_block_sha256=evolve_block_sha256,
        immutable_rails_sha256=immutable_rails_sha256,
        declared_capabilities=declared_capabilities,
        observed_effects=observed_effects,
        violations=violations,
        verified=verified,
        exit_code=exit_code,
        certificate_sha256=cert_sha,
    )


def verify_capability_certificate(
    source: str,
    certificate: CapabilityCertificate | Mapping[str, Any] | None = None,
    *,
    target: str = "<evolve_block>",
    declared_capabilities: Sequence[str] = (),
) -> tuple[bool, CapabilityCertificate, list[str]]:
    """Verify ``source`` and optional ``certificate`` fail-closed.

    Returns ``(ok, fresh_certificate, reasons)``.
    If ``certificate`` is provided, verifies ``evolve_block_sha256``,
    ``immutable_rails_sha256``, and ``certificate_sha256`` integrity as well as
    re-running AST verification so forged or rail-drifted certificates are
    always rejected.
    """
    fresh = issue_capability_certificate(
        source,
        target=target,
        declared_capabilities=declared_capabilities,
    )
    reasons: list[str] = []

    if not fresh.verified:
        for v in fresh.violations:
            reasons.append(f"[{v.code}] L{v.lineno}: {v.message}")

    if certificate is not None:
        if not isinstance(certificate, (CapabilityCertificate, Mapping)):
            reasons.append(
                f"[PC2-CERT-05] certificate must be CapabilityCertificate or Mapping, got {type(certificate).__name__}"
            )
        else:
            cert_dict = certificate.to_dict() if isinstance(certificate, CapabilityCertificate) else dict(certificate)
            if cert_dict.get("schema_version") != CERTIFICATE_SCHEMA_VERSION:
                reasons.append(
                    f"[PC2-CERT-05] invalid schema_version: expected {CERTIFICATE_SCHEMA_VERSION!r}, got {cert_dict.get('schema_version')!r}"
                )
            if cert_dict.get("certificate_type") != CERTIFICATE_TYPE:
                reasons.append(
                    f"[PC2-CERT-05] invalid certificate_type: expected {CERTIFICATE_TYPE!r}, got {cert_dict.get('certificate_type')!r}"
                )
            block_mode = cert_dict.get("block_mode")
            if block_mode != fresh.block_mode:
                reasons.append(
                    f"[PC2-CERT-05] block_mode mismatch: expected {fresh.block_mode!r}, got {block_mode!r}"
                )
            block_count = cert_dict.get("block_count")
            if isinstance(block_count, bool) or not isinstance(block_count, int) or block_count < 0:
                reasons.append(
                    f"[PC2-CERT-05] block_count must be a non-negative int (not bool), got {block_count!r}"
                )
            elif block_count != fresh.block_count:
                reasons.append(
                    f"[PC2-CERT-05] block_count mismatch: expected {fresh.block_count!r}, got {block_count!r}"
                )
            declared_caps = cert_dict.get("declared_capabilities")
            if not isinstance(declared_caps, (list, tuple)) or not all(
                isinstance(c, str) for c in declared_caps
            ):
                reasons.append(
                    f"[PC2-CERT-05] declared_capabilities must be a list/tuple of strings, got {type(declared_caps).__name__}"
                )
            elif sorted(set(declared_caps)) != list(fresh.declared_capabilities):
                reasons.append(
                    f"[PC2-CERT-05] declared_capabilities mismatch: expected {list(fresh.declared_capabilities)!r}, got {sorted(set(declared_caps))!r}"
                )
            exit_code = cert_dict.get("exit_code")
            if isinstance(exit_code, bool) or exit_code != 0:
                reasons.append(
                    f"[PC2-CERT-05] exit_code must be int 0 (not bool), got {exit_code!r}"
                )
            violations = cert_dict.get("violations")
            if not isinstance(violations, (list, tuple)):
                reasons.append(
                    f"[PC2-CERT-05] violations must be a list or tuple, got {type(violations).__name__}"
                )
            elif cert_dict.get("verified") is True and len(violations) > 0:
                reasons.append(
                    f"[PC2-CERT-05] verified=True certificate cannot contain {len(violations)} violation(s)"
                )
            expected_cert_sha = cert_dict.get("certificate_sha256")
            try:
                recomputed_cert_sha = compute_certificate_sha256(cert_dict)
            except (TypeError, ValueError) as exc:
                reasons.append(
                    f"[PC2-CERT-01] failed to compute certificate_sha256: {exc.__class__.__name__}: {exc}"
                )
            else:
                if not expected_cert_sha or expected_cert_sha != recomputed_cert_sha:
                    reasons.append(
                        f"[PC2-CERT-01] certificate_sha256 mismatch: expected {expected_cert_sha!r}, got {recomputed_cert_sha!r}"
                    )
            if cert_dict.get("evolve_block_sha256") != fresh.evolve_block_sha256:
                reasons.append(
                    f"[PC2-CERT-02] evolve_block_sha256 mismatch: cert={cert_dict.get('evolve_block_sha256')!r}, actual={fresh.evolve_block_sha256!r}"
                )
            if cert_dict.get("verified") is not True:
                reasons.append("[PC2-CERT-03] certificate is not marked verified=True")
            cert_rails_sha = cert_dict.get("immutable_rails_sha256")
            if not cert_rails_sha or cert_rails_sha != fresh.immutable_rails_sha256:
                reasons.append(
                    f"[PC2-CERT-04] immutable_rails_sha256 mismatch: cert={cert_rails_sha!r}, actual={fresh.immutable_rails_sha256!r}"
                )

    ok = len(reasons) == 0
    _emit_rsi_decision_effect(
        action="verify_capability_certificate",
        consumer_id="fractalpus.proof_verifier_and_immutable_rails_consumer",
        activation_mechanism="fractalpus/rsi/capability_proof.py:verify_capability_certificate",
        surface="pre_tool_use",
        event="capability_certificate_verified",
        before=f"cert:{target}:unverified",
        after=f"cert:{target}:{'verified' if ok else 'rejected'}:violations={len(reasons)}",
        receipt_id=f"pc2-verify:{fresh.certificate_sha256[:16]}",
        effective=True,
        detail={
            "ok": ok,
            "target": target,
            "violation_count": len(reasons),
            "certificate_sha256": fresh.certificate_sha256,
        },
    )
    return ok, fresh, reasons
