"""Pure, stateless helper cells extracted from dual_blade_scope_scorer & wave_compiler.

FW-3 #9043 (Epic #9037) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.epistemic_calibration.dual_blade_scope_scorer``
  or ``fractalpus.architect.wave_compiler`` at module load time.
- Uses ``datetime.timezone.utc`` (never ``datetime.UTC``).
- Zero ``INVENTED_CAP`` constants, zero secrets, zero host home paths.
"""

from __future__ import annotations

import ast
import json
import os
import posixpath
import re
import shlex
import tempfile
import textwrap
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants shared by dual_blade_scope_scorer pure helpers
# ---------------------------------------------------------------------------

_DEF_LINE_RE = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_CLASS_LINE_RE = re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_CLI_ADD_PARSER_RE = re.compile(r"""add_parser\(\s*["']([a-zA-Z0-9][a-zA-Z0-9_-]*)["']""")
_CLI_COMMAND_SPEC_RE = re.compile(
    r"""CommandSpec\([^)]*?name\s*=\s*["']([a-zA-Z0-9][a-zA-Z0-9_-]*)["']"""
)
_CLI_HANDLER_DICT_RE = re.compile(
    r"""_SUBCOMMAND_HANDLERS\s*=\s*\{([^}]*)\}""", re.DOTALL
)
_DICT_KEY_STR_RE = re.compile(r"""["']([a-zA-Z0-9][a-zA-Z0-9_-]*)["']\s*:""")

_NEGATIVE_TEST_RE = re.compile(
    r"\b(?:"
    r"pytest\.raises|assertRaises|raises\s*\(|"
    r"invalid|malformed|error|fail|fails|failed|failure|"
    r"negative|edge|empty|boundary|reject|rejected|missing|"
    r"forbidden|hold|zero"
    r")\b",
    re.IGNORECASE,
)
_ASSERT_LINE_RE = re.compile(
    r"\b(?:assert\b|self\.assert[A-Za-z_]+\s*\(|pytest\.raises\s*\()"
)

_CLAUSE_SPLIT_SEPARATORS: tuple[str, ...] = (";", "\u2014", "|", " -- ")
_CLAUSE_CONJUNCTIONS: frozenset[str] = frozenset(
    {"but", "however", "although", "except", "yet", "though"}
)
_DEFERRAL_PHRASES: tuple[str, ...] = (
    "deferred to v2",
    "defer to v2",
    "defer for now",
    "punt to v2",
    "skip for now",
    "out of scope for now",
    "follow-up pr",
    "followup pr",
    "later pr",
    "in a future pr",
    "phase 2 stub",
    "phase2 stub",
    "todo: implement later",
    "todo implement later",
    "fixme: implement later",
    "fixme implement later",
)
_DEFERRAL_NEGATION_WORDS: frozenset[str] = frozenset(
    {
        "no",
        "zero",
        "never",
        "not",
        "without",
        "avoid",
        "avoids",
        "avoided",
        "avoiding",
        "reject",
        "rejects",
        "rejected",
        "rejecting",
        "eliminate",
        "eliminates",
    }
)
_COMPARISON_ASSIGN_RE = re.compile(
    r"""(?:\b|["'])([A-Za-z_][A-Za-z0-9_]*)(?:["'])?\s*(>=|<=|>|<|==|=|:)\s*(\d+(?:\.\d+)?)\b"""
)
_THRESHOLD_BRIEF_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*(?:coverage|threshold|precision|recall|accuracy|score|rate|error|latency|tolerance|floor|ceil|min|max)[A-Za-z0-9_]*)\s*(>=|<=|>|<|=)\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_THRESHOLD_BRIEF_GENERIC_RE = re.compile(
    r"\b((?:min|max|floor|ceil)_[A-Za-z0-9_]+|[A-Za-z0-9_]+_(?:min|max|threshold|coverage|tolerance))\s*(>=|<=|>|<|=)\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Pure helpers extracted from dual_blade_scope_scorer.py
# ---------------------------------------------------------------------------


def clamp01(value: float) -> float:
    """Clamp a numeric value into ``[0.0, 1.0]``."""
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return float(value)


def dedupe_keep_order(items: Sequence[str]) -> list[str]:
    """Deduplicate string items while preserving first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def normalize_scorer_path(raw: str) -> str:
    """Normalize a diff/repo path to POSIX slashes without leading ``./``."""
    return raw.strip().replace("\\", "/").lstrip("./")


def is_test_path(path: str) -> bool:
    """Return True when ``path`` looks like a Python test module."""
    norm = path.replace("\\", "/").lower()
    base = norm.rsplit("/", 1)[-1]
    return (
        "/tests/" in f"/{norm}"
        or base.startswith("test_")
        or base.endswith("_test.py")
    )


def is_init_path(path: str) -> bool:
    """Return True when ``path`` is a Python package ``__init__.py``."""
    norm = path.replace("\\", "/")
    return norm.rsplit("/", 1)[-1] == "__init__.py"


def is_trivial_return_expr(expr: ast.expr | None) -> bool:
    """Return True for trivial constant/empty container return expressions."""
    if expr is None:
        return True
    if isinstance(expr, ast.Constant):
        return expr.value in (None, True, False, 0, 0.0, "")
    if isinstance(expr, (ast.Dict, ast.List, ast.Tuple, ast.Set)):
        return len(getattr(expr, "elts", getattr(expr, "keys", []))) == 0
    return False


def is_not_implemented_raise(node: ast.stmt) -> bool:
    """Return True when ``node`` raises ``NotImplementedError``."""
    if not isinstance(node, ast.Raise) or node.exc is None:
        return False
    exc = node.exc
    if isinstance(exc, ast.Name) and exc.id == "NotImplementedError":
        return True
    if (
        isinstance(exc, ast.Call)
        and isinstance(exc.func, ast.Name)
        and exc.func.id == "NotImplementedError"
    ):
        return True
    return False


def is_abstract_decorated(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True when a function is decorated with ``abstractmethod``."""
    for dec in node.decorator_list:
        if isinstance(dec, ast.Name) and dec.id == "abstractmethod":
            return True
        if isinstance(dec, ast.Attribute) and dec.attr == "abstractmethod":
            return True
    return False


def is_protocol_class(node: ast.ClassDef) -> bool:
    """Return True when a class inherits from ``Protocol``."""
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id == "Protocol":
            return True
        if isinstance(base, ast.Attribute) and base.attr == "Protocol":
            return True
    return False


def is_stub_function_node(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True when a function body is empty, pass, ellipsis, NotImplemented, or trivial return."""
    body = list(node.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if not body:
        return True
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return True
    if (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    ):
        return True
    if is_not_implemented_raise(stmt):
        return True
    if isinstance(stmt, ast.Return) and is_trivial_return_expr(stmt.value):
        return True
    return False


def is_assert_call(node: ast.Call) -> bool:
    """Return True when an AST call represents a test assertion or ``pytest.raises``."""
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr.startswith("assert"):
            return True
        if (
            func.attr == "raises"
            and isinstance(func.value, ast.Name)
            and func.value.id == "pytest"
        ):
            return True
    if isinstance(func, ast.Name) and func.id == "raises":
        return True
    return False


def extract_from_ast_tree(
    tree: ast.AST,
    *,
    is_test_file: bool,
    is_init_file: bool,
    functions: list[str],
    classes: list[str],
    test_functions: list[str],
    stubs: list[str],
) -> tuple[int, int]:
    """Walk parsed AST and collect symbols, assertions, negative tests, stubs."""
    assertions = 0
    negative_tests = 0
    protocol_methods: set[int] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            classes.append(node.name)
            if is_protocol_class(node):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        protocol_methods.add(id(item))

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(node.name)
            is_test_fn = node.name.startswith("test_")
            if is_test_fn:
                test_functions.append(node.name)
                try:
                    seg = ast.unparse(node)
                except Exception:
                    seg = node.name
                if _NEGATIVE_TEST_RE.search(seg):
                    negative_tests += 1
            if (
                not is_test_file
                and not is_init_file
                and not is_abstract_decorated(node)
                and id(node) not in protocol_methods
                and is_stub_function_node(node)
            ):
                stubs.append(node.name)
        elif isinstance(node, ast.Assert):
            assertions += 1
        elif isinstance(node, ast.Call) and is_assert_call(node):
            assertions += 1

    return assertions, negative_tests


def extract_cli_commands_from_text(text: str) -> list[str]:
    """Extract CLI subcommand names from argparse/CommandSpec/handler dicts."""
    found: list[str] = []
    for m in _CLI_ADD_PARSER_RE.finditer(text):
        found.append(m.group(1))
    for m in _CLI_COMMAND_SPEC_RE.finditer(text):
        found.append(m.group(1))
    for dm in _CLI_HANDLER_DICT_RE.finditer(text):
        for km in _DICT_KEY_STR_RE.finditer(dm.group(1)):
            found.append(km.group(1))
    return found


def parse_python_hunks(
    file_path: str,
    hunk_chunks: list[list[tuple[int, str]]],
) -> tuple[list[str], list[str], list[str], int, int, list[str], list[str]]:
    """Parse added Python lines using full-module AST, hunk AST, and regex fallback."""
    is_test = is_test_path(file_path)
    is_init = is_init_path(file_path)
    functions: list[str] = []
    classes: list[str] = []
    test_functions: list[str] = []
    stubs: list[str] = []
    warnings: list[str] = []
    assertions = 0
    negative_tests = 0

    all_added_text = "\n".join(text for chunk in hunk_chunks for _, text in chunk)
    if not all_added_text.strip():
        return functions, classes, test_functions, 0, 0, stubs, warnings

    try:
        tree = ast.parse(all_added_text, filename=file_path)
        a, n = extract_from_ast_tree(
            tree,
            is_test_file=is_test,
            is_init_file=is_init,
            functions=functions,
            classes=classes,
            test_functions=test_functions,
            stubs=stubs,
        )
        return functions, classes, test_functions, a, n, stubs, warnings
    except SyntaxError as module_err:
        parsed_any = False
        unparsed_chunks: list[str] = []
        for chunk in hunk_chunks:
            chunk_text = textwrap.dedent("\n".join(text for _, text in chunk))
            if not chunk_text.strip():
                continue
            try:
                tree = ast.parse(chunk_text, filename=file_path)
                parsed_any = True
                a, n = extract_from_ast_tree(
                    tree,
                    is_test_file=is_test,
                    is_init_file=is_init,
                    functions=functions,
                    classes=classes,
                    test_functions=test_functions,
                    stubs=stubs,
                )
                assertions += a
                negative_tests += n
            except SyntaxError:
                unparsed_chunks.append(chunk_text)

        if unparsed_chunks:
            for fragment in unparsed_chunks:
                lines = fragment.splitlines()
                for idx, line in enumerate(lines):
                    cm = _CLASS_LINE_RE.match(line)
                    if cm:
                        classes.append(cm.group(1))
                    dm = _DEF_LINE_RE.match(line)
                    if dm:
                        fn_name = dm.group(1)
                        functions.append(fn_name)
                        if fn_name.startswith("test_"):
                            test_functions.append(fn_name)
                            if _NEGATIVE_TEST_RE.search(line):
                                negative_tests += 1
                        if not is_test and not is_init:
                            next_lines = [
                                ln.strip() for ln in lines[idx + 1 : idx + 3] if ln.strip()
                            ]
                            if next_lines and next_lines[0] in {"pass", "..."}:
                                stubs.append(fn_name)
                            elif next_lines and next_lines[0].startswith(
                                "raise NotImplementedError"
                            ):
                                stubs.append(fn_name)
                    if _ASSERT_LINE_RE.search(line):
                        assertions += 1
            if not parsed_any:
                warnings.append(
                    f"{file_path}: syntax fallback ({module_err.msg} at line {module_err.lineno})"
                )

    return functions, classes, test_functions, assertions, negative_tests, stubs, warnings


def is_valid_unified_diff(diff_text: str) -> bool:
    """Return True if diff_text is empty/whitespace or looks like a unified diff."""
    text = str(diff_text or "")
    if not text.strip():
        return True
    if "diff --git " in text or "\n@@ " in text or text.startswith("@@ "):
        return True
    has_old = text.startswith("--- ") or "\n--- " in text
    has_new = text.startswith("+++ ") or "\n+++ " in text
    return has_old and has_new


def strip_py_comment(line: str) -> str:
    """Strip trailing Python # comments outside quoted strings."""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote is not None:
            escaped = True
            continue
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in {"'", '"'}:
            in_quote = ch
        elif ch == "#":
            return line[:idx]
    return line


def is_truthy_env(name: str) -> bool:
    """Return True if environment variable ``name`` is set to a truthy value."""
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def split_clauses_s0(text: str) -> list[str]:
    """Deterministic S0 clause splitter without brittle semantic regexes."""
    normalized = text
    for sep in _CLAUSE_SPLIT_SEPARATORS:
        normalized = normalized.replace(sep, "\n")
    for punct in (". ", "! ", "? "):
        normalized = normalized.replace(punct, ".\n")
    clauses: list[str] = []
    for chunk in normalized.splitlines():
        words = chunk.split()
        current: list[str] = []
        for word in words:
            cleaned = word.strip(",.:;()[]\"'").lower()
            if cleaned in _CLAUSE_CONJUNCTIONS and current:
                clauses.append(" ".join(current))
                current = []
                continue
            current.append(word)
        if current:
            clauses.append(" ".join(current))
    return clauses


def find_deferral_phrase_s0(clause: str) -> tuple[int, str] | None:
    """Plain token/substring scan for deferral cues (offline S0 fallback)."""
    lowered = " ".join(clause.lower().split())
    best_idx = -1
    best_phrase = ""
    for phrase in _DEFERRAL_PHRASES:
        idx = lowered.find(phrase)
        if idx != -1 and (best_idx == -1 or idx < best_idx):
            best_idx = idx
            best_phrase = phrase
    if best_idx == -1:
        return None
    return best_idx, best_phrase


def has_negation_before_s0(clause: str, match_idx: int) -> bool:
    """Return True when a negation word precedes ``match_idx`` in ``clause``."""
    prefix = " ".join(clause.lower().split())[:match_idx]
    for raw_tok in prefix.split():
        tok = raw_tok.strip(",.:;()[]\"'!?-").lower()
        if tok in _DEFERRAL_NEGATION_WORDS:
            return True
    return False


def is_stub_deferral_s0(clause: str, phrase: str) -> bool:
    """Return True when a deferral clause refers to a phase-2 or v2 stub."""
    lowered = " ".join(clause.lower().split())
    if "phase 2 stub" in phrase or "phase2 stub" in phrase:
        return True
    if "deferred to v2" in lowered and "stub" in lowered.split():
        return True
    return False


def scan_text_for_deferrals(
    text: str,
    *,
    file_path: str,
    line_number: int,
    finding_factory: Callable[..., Any],
) -> list[Any]:
    """Scan text clauses for ungrounded deferral phrases using S0 rules."""
    findings: list[Any] = []
    for clause in split_clauses_s0(text):
        stripped = clause.strip()
        if not stripped:
            continue
        found = find_deferral_phrase_s0(stripped)
        if found is None:
            continue
        match_idx, phrase = found
        if has_negation_before_s0(stripped, match_idx):
            continue
        severity = "P0" if is_stub_deferral_s0(stripped, phrase) else "P1"
        findings.append(
            finding_factory(
                family="deferred_to_v2",
                severity=severity,
                evidence=phrase,
                message=(
                    f"Ungrounded deferral '{phrase}' detected in "
                    f"{file_path or 'pr_summary'}."
                ),
                file_path=file_path,
                line_number=line_number,
            )
        )
    return findings


def extract_numeric_assignments(
    lines: list[tuple[int, str]],
) -> dict[str, list[tuple[int, str, float]]]:
    """Extract numeric assignment/comparison tuples from diff lines."""
    extracted: dict[str, list[tuple[int, str, float]]] = {}
    for line_no, text in lines:
        stripped = text.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for match in _COMPARISON_ASSIGN_RE.finditer(text):
            name = match.group(1)
            op = match.group(2)
            try:
                val = float(match.group(3))
            except ValueError:
                continue
            extracted.setdefault(name, []).append((line_no, op, val))
    return extracted


def extract_brief_threshold_ops(brief_text: str) -> dict[str, str]:
    """Extract expected threshold comparison operators from a brief."""
    ops: dict[str, str] = {}
    for pat in (_THRESHOLD_BRIEF_RE, _THRESHOLD_BRIEF_GENERIC_RE):
        for match in pat.finditer(str(brief_text or "")):
            name = match.group(1).strip().lower()
            if name != "min_tests":
                ops[name] = match.group(2)
    return ops


# ---------------------------------------------------------------------------
# Pure helpers extracted from wave_compiler.py
# ---------------------------------------------------------------------------


def norm_native_path(raw: str) -> str:
    """Normalize a native file path to POSIX slashes without leading ``./``."""
    return str(raw or "").replace("\\", "/").lstrip("./")


def atomic_write_text(path: Path, text: str) -> str:
    """Atomically write UTF-8 text to ``path`` using temp-file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".wave_compile_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path.as_posix()


def atomic_write_json(path: Path, payload: Any) -> str:
    """Atomically write JSON payload to ``path``."""
    return atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=False) + "\n")


def count_file_lines(abs_path: Path) -> int:
    """Count lines in a text file, returning 0 on read error or empty file."""
    try:
        text = abs_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 0
    if not text:
        return 0
    return len(text.splitlines())


def estimate_file_tokens(abs_path: Path) -> int:
    """Estimate token count from file byte size (~4 bytes/token)."""
    try:
        size_bytes = abs_path.stat().st_size
    except OSError:
        return 0
    return max(1, size_bytes // 4) if size_bytes > 0 else 0


def discover_polyglot_files(
    root: Path,
    target_files: Sequence[str] | None,
    *,
    include_tests: bool,
    ext_to_lang: Mapping[str, str],
    skip_dirs: frozenset[str],
    test_dirs: frozenset[str],
    is_test_file_fn: Callable[[str], bool],
    normalize_rel_path_fn: Callable[..., str],
    path_within_root_fn: Callable[[Path, Path], bool],
) -> tuple[list[str], dict[str, int]]:
    """Discover polyglot source files and language counts."""
    files: list[str] = []
    lang_counts: Counter[str] = Counter()

    if target_files is not None:
        seen: set[str] = set()
        for raw in target_files:
            norm = normalize_rel_path_fn(raw, root=root)
            if not norm or norm in seen or not (root / norm).is_file():
                continue
            seen.add(norm)
            files.append(norm)
        files.sort()
        for rel in files:
            ext = posixpath.splitext(rel)[1].lower()
            lang = ext_to_lang.get(ext, "other")
            lang_counts[lang] += 1
        return files, dict(sorted(lang_counts.items()))

    if not root.exists():
        return [], {}

    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=True):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in skip_dirs
            and (include_tests or d not in test_dirs)
            and path_within_root_fn(root, Path(dirpath) / d)
        )
        for fname in sorted(filenames):
            if not include_tests and is_test_file_fn(fname):
                continue
            ext = os.path.splitext(fname)[1].lower()
            lang = ext_to_lang.get(ext)
            if not lang:
                continue
            abs_p = Path(dirpath) / fname
            if not abs_p.is_file():
                continue
            rel = os.path.relpath(str(abs_p), root_str).replace("\\", "/")
            norm = normalize_rel_path_fn(rel, root=root)
            if norm:
                files.append(norm)
                lang_counts[lang] += 1

    files.sort()
    return files, dict(sorted(lang_counts.items()))


def extract_regex_import_edges(
    root: Path,
    files: Sequence[str],
    *,
    ext_to_lang: Mapping[str, str],
    normalize_rel_path_fn: Callable[..., str],
    py_import_re: re.Pattern[str],
    ts_import_re: re.Pattern[str],
    gd_load_re: re.Pattern[str],
    blood_import_re: re.Pattern[str],
    rs_use_re: re.Pattern[str],
    go_import_re: re.Pattern[str],
) -> set[tuple[str, str]]:
    """Lightweight regex fallback to catch directed (importer -> imported) edges across polyglot files."""
    file_set = set(files)
    by_stem: dict[str, list[str]] = defaultdict(list)
    by_module: dict[str, str] = {}
    for rel in files:
        stem = posixpath.splitext(posixpath.basename(rel))[0]
        by_stem[stem].append(rel)
        no_ext = posixpath.splitext(rel)[0]
        by_module[no_ext.replace("/", ".")] = rel
        if rel.endswith("/__init__.py"):
            pkg = posixpath.dirname(rel).replace("/", ".")
            by_module[pkg] = rel

    directed: set[tuple[str, str]] = set()
    for src in files:
        abs_p = root / src
        try:
            text = abs_p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        ext = posixpath.splitext(src)[1].lower()
        src_dir = posixpath.dirname(src)
        candidates: list[str] = []

        if ext == ".py":
            for line in text.splitlines():
                m = py_import_re.match(line)
                if not m:
                    continue
                if m.group(1):
                    candidates.append(m.group(1).lstrip("."))
                elif m.group(2):
                    for part in m.group(2).split(","):
                        tok = part.strip().split(" as ")[0].strip()
                        if tok:
                            candidates.append(tok)
        elif ext in (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"):
            for m in ts_import_re.finditer(text):
                spec = m.group(1) or m.group(2) or m.group(3) or ""
                if spec:
                    candidates.append(spec)
        elif ext in (".gd", ".tscn"):
            for m in gd_load_re.finditer(text):
                candidates.append(m.group(1))
        elif ext == ".blood":
            for line in text.splitlines():
                m = blood_import_re.match(line)
                if m:
                    candidates.append(m.group(1))
        elif ext == ".rs":
            for line in text.splitlines():
                m = rs_use_re.match(line)
                if m:
                    candidates.append(m.group(1).replace("::", "/"))
        elif ext == ".go":
            for line in text.splitlines():
                m = go_import_re.match(line)
                if m:
                    candidates.append(m.group(1))

        for raw_spec in candidates:
            spec = raw_spec.strip()
            if not spec:
                continue
            norm_direct = normalize_rel_path_fn(spec)
            if norm_direct in file_set and norm_direct != src:
                directed.add((src, norm_direct))
                continue
            if spec.startswith("."):
                joined = normalize_rel_path_fn(posixpath.join(src_dir, spec))
                if joined in file_set and joined != src:
                    directed.add((src, joined))
                    continue
                for try_ext in ext_to_lang:
                    if (joined + try_ext) in file_set and (joined + try_ext) != src:
                        directed.add((src, joined + try_ext))
                        break
                continue
            if spec in by_module and by_module[spec] != src:
                directed.add((src, by_module[spec]))
                continue
            tail = spec.replace("::", "/").replace(".", "/").rstrip("/").split("/")[-1]
            matches = [p for p in by_stem.get(tail, ()) if p != src]
            if len(matches) == 1:
                directed.add((src, matches[0]))

    return directed


def detect_hot_lock_reasons(
    *,
    lines: int,
    import_fan_in: int,
    commit_touches: int,
    is_dispatch_hub: bool,
    hot_lock_loc_threshold: int,
    hot_lock_fan_in_churn_threshold: int,
) -> list[str]:
    """Classify why a file qualifies as a Stage-0 hot-lock candidate."""
    reasons: list[str] = []
    if lines > hot_lock_loc_threshold:
        reasons.append(f"loc_exceeds_{hot_lock_loc_threshold} ({lines} lines)")
    if (
        import_fan_in >= 2
        and (import_fan_in * max(1, commit_touches)) >= hot_lock_fan_in_churn_threshold
    ):
        reasons.append(
            f"fan_in_churn_{import_fan_in}x{max(1, commit_touches)}_ge_{hot_lock_fan_in_churn_threshold}"
        )
    if is_dispatch_hub and lines >= 600:
        reasons.append(f"dispatch_hub_with_{lines}_lines")
    return reasons


def render_apply_command(argv: list[str]) -> str:
    """Display only. Automation should pass architect_apply_argv without a shell."""
    if os.name != "nt":
        return shlex.join(argv)
    if not re.search(r'[$`"%!“”„]', argv[-1]):
        return " ".join([*argv[:-1], f'"{argv[-1]}"'])
    path = re.sub("[‘’‚‛']", lambda m: m[0] * 2, argv[-1])
    return " ".join([*argv[:-1], f"'{path}'"])


def render_lane_brief(
    lane: Mapping[str, Any],
    *,
    epic_description: str,
    epic_issue: int | str | None,
) -> str:
    """Render a Markdown brief for a compiled wave lane."""
    slot = str(lane.get("slot") or "")
    title = str(lane.get("title") or slot)
    stage = int(lane.get("stage", 3))
    globs = list(lane.get("owned_globs") or [])
    files = list(lane.get("files") or [])
    depends_on = list(lane.get("depends_on") or [])
    squad = lane.get("squad_binding") if isinstance(lane.get("squad_binding"), Mapping) else {}

    lines: list[str] = [
        f"# Lane Brief: {slot}",
        "",
        f"- **Title**: {title}",
        f"- **Stage**: Stage-{stage} ({'Strangler-Fig Pre-Split' if stage == 0 else 'AST-Disjoint Micro-Lane'})",
    ]
    if epic_issue is not None:
        lines.append(f"- **Epic Issue**: #{epic_issue}")
    if epic_description:
        lines.append(f"- **Epic**: {epic_description}")
    if depends_on:
        lines.append(f"- **Depends On**: {', '.join(depends_on)}")
    if squad:
        lines.append(
            f"- **Squad**: `{squad.get('squad_id', '')}` (role=`{squad.get('role', 'implementer')}`, "
            f"domain=`{squad.get('domain', 'core')}`)"
        )
    lines.append("")
    lines.append("## Owned Globs (Strictly Disjoint)")
    for g in globs:
        lines.append(f"- `{g}`")
    lines.append("")
    lines.append("## Target Files")
    for f in files:
        lines.append(f"- `{f}`")

    if lane.get("is_stage0_strangler_lane"):
        lines.append("")
        lines.append("## Stage-0 Strangler-Fig Pre-Split")
        shell = "PowerShell" if os.name == "nt" else "POSIX sh"
        lines.append(f"- **Command** ({shell}): `{lane['architect_apply_command']}`")
        reasons = list(lane.get("hot_lock_reasons") or [])
        if reasons:
            lines.append(f"- **Hot-Lock Reasons**: {', '.join(reasons)}")
        cells = list(lane.get("proposed_cells") or [])
        if cells:
            lines.append(f"- **Proposed Cells**: {len(cells)}")

    lines.append("")
    return "\n".join(lines)


def normalize_epic_issue_int(epic_issue: int | str | None) -> int | None:
    """Normalize an epic issue identifier to a positive integer or ``None``."""
    if epic_issue is None or isinstance(epic_issue, bool):
        return None
    if isinstance(epic_issue, int):
        return epic_issue if epic_issue >= 1 else None
    text = str(epic_issue).strip().lstrip("#")
    if text.isdigit():
        val = int(text)
        return val if val >= 1 else None
    return None


def build_board_apply_plan(
    *,
    epic_description: str,
    epic_issue_int: int | None,
    stage0_lanes: Sequence[Mapping[str, Any]],
    micro_lanes: Sequence[Mapping[str, Any]],
    schema_version: str,
    repo_slug: str = "",
) -> dict[str, Any]:
    """Build the board apply plan payload for compiled wave lanes."""
    all_lanes = [*stage0_lanes, *micro_lanes]
    if not all_lanes:
        return {
            "schema_version": schema_version,
            "repo": repo_slug,
            "epics": [],
            "standalone_issues": [],
        }

    level = "L2" if len(all_lanes) >= 15 else "L3"
    sub_issues: list[dict[str, Any]] = []
    for lane in all_lanes:
        slot = str(lane["slot"])
        labels = ["type:feature", f"level:{level}", "status:ready"]
        command = {}
        if lane.get("is_stage0_strangler_lane"):
            command = {
                "architect_apply_argv": list(lane["architect_apply_argv"]),
                "architect_apply_command": lane["architect_apply_command"],
            }
        sub_issues.append(
            {
                **command,
                "key": slot,
                "title": str(lane["title"]),
                "body": str(lane.get("brief_markdown") or lane["title"]),
                "status": "ready",
                "labels": labels,
                "owned_globs": list(lane["owned_globs"]),
            }
        )

    epic_entry: dict[str, Any] = {
        "key": "epic_wave",
        "title": epic_description.strip() or "Compiled Parallel Wave",
        "status": "ready",
        "labels": ["type:epic", "level:L0", "status:ready"],
        "sub_issues": sub_issues,
    }
    if epic_issue_int is not None:
        epic_entry["existing_issue"] = epic_issue_int

    return {
        "schema_version": schema_version,
        "repo": repo_slug,
        "epics": [epic_entry],
        "standalone_issues": [],
    }


def build_bus_launch_manifest(
    *,
    run_id: str,
    root: Path,
    epic_issue_int: int | None,
    parent_cid: str,
    granularity: str,
    stage0_lanes: Sequence[Mapping[str, Any]],
    micro_lanes: Sequence[Mapping[str, Any]],
    repo_slug: str,
    bus_manifest_schema_version: str,
    wave_compiler_version: str,
    voi_priority_map: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Build the bus launch manifest payload for compiled wave lanes."""
    priority_map = voi_priority_map or {}
    conversations: list[dict[str, Any]] = []
    for lane in [*stage0_lanes, *micro_lanes]:
        squad = lane.get("squad_binding") if isinstance(lane.get("squad_binding"), Mapping) else {}
        lane_files = list(lane.get("files") or [])
        voi_priority = max(
            (float(priority_map.get(f, 0.0)) for f in lane_files),
            default=0.0,
        )
        is_s0 = bool(lane.get("is_stage0_strangler_lane"))
        conv: dict[str, Any] = {
            "slot": str(lane["slot"]),
            "title": str(lane["title"]),
            "level": "L2",
            "role": str(squad.get("role") or "implementer"),
            "stage": int(lane.get("stage", 3)),
            "is_stage0_strangler_lane": is_s0,
            "depends_on": list(lane.get("depends_on") or []),
            "owned_globs": list(lane["owned_globs"]),
            "files": lane_files,
            "brief_file": lane["brief_path"],
            "output_dir": lane["output_dir"],
            "brief_markdown": str(lane.get("brief_markdown") or ""),
            "speciated_squad": dict(squad),
            "voi_priority": round(voi_priority, 6),
        }
        if is_s0 and lane.get("architect_apply_command"):
            conv["architect_apply_argv"] = list(lane["architect_apply_argv"])
            conv["architect_apply_command"] = str(lane["architect_apply_command"])
        if parent_cid:
            conv["parent_conversation_id"] = parent_cid
        if epic_issue_int is not None:
            conv["epic_issue"] = epic_issue_int
        conversations.append(conv)

    metadata: dict[str, Any] = {
        "parallelism_mode": "unlimited",
        "granularity": granularity,
        "stage0_strangler_slots": [str(ln["slot"]) for ln in stage0_lanes],
        "micro_lane_slots": [str(ln["slot"]) for ln in micro_lanes],
        "wave_compiler_version": wave_compiler_version,
    }
    if repo_slug:
        metadata["repo_slug"] = repo_slug

    manifest: dict[str, Any] = {
        "schema_version": bus_manifest_schema_version,
        "run_id": run_id,
        "auto_role_layer": "L2",
        "parent_conversation_id": parent_cid,
        "repo_root": root.as_posix(),
        "metadata": metadata,
        "tags": ["architect", "wave-compiler", f"granularity:{granularity}"],
        "conversations": conversations,
    }
    if epic_issue_int is not None:
        manifest["epic_issue"] = epic_issue_int
    return manifest


def write_wave_artifacts(
    report: dict[str, Any],
    output_dir: str | Path | None,
    board_plan_out: str | Path | None,
    bus_manifest_out: str | Path | None,
    *,
    suppress_manifest: bool = False,
) -> None:
    """Finish all requested JSON writes before the compiler can claim credit."""
    written = report["written_artifacts"]
    out = Path(output_dir).resolve() if output_dir is not None else None
    for key, extra in (
        ("board_apply_plan", board_plan_out),
        ("bus_launch_manifest", bus_manifest_out),
    ):
        if key == "bus_launch_manifest" and suppress_manifest:
            continue
        if out is not None:
            written[key] = atomic_write_json(out / f"{key}.json", report[key])
        if extra is not None:
            written[f"{key}_out"] = atomic_write_json(Path(extra).absolute(), report[key])
    if out is not None:
        written["wave_compile_report"] = atomic_write_json(out / "wave_compile_report.json", report)


def format_wave_compile_summary(report: Mapping[str, Any]) -> str:
    """Format a concise human-readable summary of a ``compile_parallel_wave`` report."""
    repo_root = str(report.get("repo_root") or "")
    granularity = str(report.get("granularity") or "micro")
    file_count = int(report.get("file_count") or 0)
    lane_count = int(report.get("lane_count") or 0)
    s0_count = int(report.get("stage0_strangler_count") or 0)
    micro_count = int(report.get("micro_lane_count") or 0)
    disjoint = bool(report.get("disjoint_verified", False))
    overlaps = int(report.get("overlap_count") or 0)
    voi = report.get("stage1_voi") if isinstance(report.get("stage1_voi"), Mapping) else {}
    cone = report.get("stage2_cone_audit") if isinstance(report.get("stage2_cone_audit"), Mapping) else {}
    squads = report.get("squad_binding_summary") if isinstance(report.get("squad_binding_summary"), Mapping) else {}

    lines = [
        f"Wave Compile Summary ({granularity}): {file_count} files -> {lane_count} lanes "
        f"({s0_count} Stage-0 strangler, {micro_count} micro-lanes)",
        f"Repo: {repo_root}",
        f"Disjoint: {'OK' if disjoint else 'FAILED'} (overlaps={overlaps})",
        f"Engine: {(report.get('native_architect') or {}).get('engine', 'python_fallback')} "
        f"(native={bool((report.get('native_architect') or {}).get('used_native', False))})",
        f"Stage-1 VoI: selected={voi.get('selected_count', 0)}, "
        f"skipped={voi.get('skipped_count', 0)}, "
        f"token_reduction={voi.get('token_reduction_pct', 0.0)}%",
        f"Stage-2 Cones: risk={cone.get('overall_risk_band', 'low')} "
        f"(max={cone.get('max_risk_score', 0.0)}, high_risk_pairs={len(cone.get('high_risk_pairs') or [])})",
        f"Squads: bound={squads.get('total_bound', 0)}, "
        f"unique={len(squads.get('unique_squads_used') or [])}, "
        f"warnings={squads.get('warning_count', 0)}",
    ]
    return "\n".join(lines)
