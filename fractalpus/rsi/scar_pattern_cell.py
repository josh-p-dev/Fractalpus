"""Pure-domain motif matching, AST predicate parsing, pattern inference/validation,
and glob/path normalization & matching helpers for the scar compiler.
"""

from __future__ import annotations

import ast
import re
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

_EXTENSIONS = {
    "python": ("py", "pyw", "pyi"),
    "rust": ("rs",),
    "typescript": ("ts", "tsx", "mts", "cts"),
    "javascript": ("js", "jsx", "mjs", "cjs"),
    "blood": ("blood", "bld"),
    "shell": ("sh", "bash", "zsh", "ps1", "cmd", "bat"),
}
_LANGUAGES = {
    ext: lang for lang, extensions in _EXTENSIONS.items() for ext in extensions
}
_LANGUAGES.update({"bash": "shell", "sh": "shell", "powershell": "shell"})

_FENCE = re.compile(
    r"^[ \t]*(?:~~~|```)([\w+-]*)[^\n]*\n(.*?)^[ \t]*(?:~~~|```)[ \t]*$",
    re.MULTILINE | re.DOTALL,
)
_INLINE = re.compile(r"`([^`\n]+)`")
_LINE_COL = re.compile(r"[:#]L?\d+(?:[-:]\d+)?(?:,\d+(?:[-:]\d+)?)*$")
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[/\\]")
_PATH = re.compile(
    r"(?<![\w.:/\\*?\[\]-])(?:[A-Za-z]:)?[/\\]*(?:[\w.*?\[\]!-]+[/\\]+)*"
    r"(?:[\w.*?\[\]!-]+\.(?:"
    + "|".join(_LANGUAGES)
    + r"|md|jsonl?|ya?ml|toml|txt|sql|go|cpp|c|h)\b"
    r"|(?<=[/\\])[\w.*?\[\]!-]*[*?][\w.*?\[\]!-]*)",
    re.I,
)
_SCOPE_LABEL = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?\*{0,2}"
    r"(?:scope|affected[ _](?:paths?|globs?|files?))\*{0,2}\s*[:=]"
)
_CALL = re.compile(r"\b([a-zA-Z_]\w*(?:\.\w+)*!?)\s*\(")

_PREDICATE = re.compile(
    r"ast:(?:call:[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?::(?:missing_kwarg|kwarg_true):[A-Za-z_]\w*)?"
    r"|import:[A-Za-z_]\w*|bare_except|except_pass|assert_false)"
)

_SUBPROCESS = (
    "subprocess.run",
    "subprocess.Popen",
    "subprocess.call",
    "subprocess.check_call",
    "subprocess.check_output",
)
_BANNED = ("os.system", "eval", "exec", "pickle.loads")
_WORKTREE = r"""\brm\s+-(?:rf|fr)\s+(?:--\s+)?[^\n;&|]*?worktrees?\b"""
_FORBIDDEN_TOKEN = re.compile(r"FORBIDDEN_[A-Z0-9_]{3,}")


def _language(path: str) -> str:
    return _LANGUAGES.get(path.rsplit(".", 1)[-1].lower(), "generic")


def _paths(text: str) -> list[str]:
    return list(
        dict.fromkeys(
            m[0].replace("\\", "/").removeprefix("./") for m in _PATH.finditer(text)
        )
    )


def _has_self_package_import_inversion(
    pattern: str, affected_globs: Sequence[str]
) -> bool:
    """Return True if an ast:import:<pkg> rule targets files inside <pkg>/."""
    if not pattern.startswith("ast:import:"):
        return False
    pkg = pattern.removeprefix("ast:import:").split(":", 1)[0].strip()
    if not pkg:
        return False
    if not affected_globs:
        return pkg == "fractalpus"
    for glob in affected_globs:
        norm = str(glob).replace("\\", "/").lstrip("./")
        parts = norm.split("/")
        if (
            norm == pkg
            or norm.startswith(pkg + "/")
            or f"/{pkg}/" in norm
            or norm.endswith("/" + pkg)
            or norm == "**"
            or norm.startswith("**/")
            or (len(parts) >= 2 and fnmatchcase(pkg, parts[0]))
        ):
            return True
    return False


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name(node.value)}.{node.attr}"
    return ""


def _eager_imports(node: ast.AST) -> Iterator[tuple[str, int]]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield alias.name.split(".")[0], node.lineno
    elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
        yield node.module.split(".")[0], node.lineno
    elif isinstance(node, ast.If) and _name(node.test) in (
        "TYPE_CHECKING",
        "typing.TYPE_CHECKING",
    ):
        for child in node.orelse:
            yield from _eager_imports(child)
    elif isinstance(node, ast.Try) and any(
        handler.type
        and any(
            _name(t) in ("ImportError", "builtins.ImportError", "ModuleNotFoundError")
            for t in ast.walk(handler.type)
        )
        for handler in node.handlers
    ):
        for child in [*node.handlers, *node.orelse, *node.finalbody]:
            yield from _eager_imports(child)
    else:
        for child in ast.iter_child_nodes(node):
            yield from _eager_imports(child)


class _PythonSource:
    """Parse once per file, even if many predicates apply."""

    def __init__(self, code: str):
        self.calls: dict[str, list[ast.Call]] = {}
        self.lines: dict[str, list[int]] = {}
        try:
            tree = ast.parse(code)
        except (ValueError, SyntaxError, RecursionError):
            return
        for module, line in _eager_imports(tree):
            self.lines.setdefault("ast:import:" + module, []).append(line)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                self.calls.setdefault(_name(node.func), []).append(node)
            elif isinstance(node, ast.ExceptHandler):
                if node.type is None:
                    self.lines.setdefault("ast:bare_except", []).append(node.lineno)
                if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    self.lines.setdefault("ast:except_pass", []).append(node.lineno)
            elif (
                isinstance(node, ast.Assert)
                and isinstance(node.test, ast.Constant)
                and node.test.value is False
            ):
                self.lines.setdefault("ast:assert_false", []).append(node.lineno)

    def matches(self, predicate: str) -> Iterator[int]:
        if not predicate.startswith("ast:call:"):
            yield from self.lines.get(predicate, ())
            return
        _, _, name, *condition = predicate.split(":")
        for call in self.calls.get(name, ()):
            if not condition:
                yield call.lineno
                continue
            op, key = condition
            kwargs = {kw.arg: kw.value for kw in call.keywords}
            value = kwargs.get(key)
            if op == "missing_kwarg" and key not in kwargs and None not in kwargs:
                yield call.lineno
            elif (
                op == "kwarg_true"
                and isinstance(value, ast.Constant)
                and value.value is True
            ):
                yield call.lineno


def _matches(
    rule: Any, text: str, source: _PythonSource | None = None
) -> Iterator[int]:
    pattern = rule.pattern_or_ast_predicate
    if rule.kind == "ast_predicate":
        yield from (source or _PythonSource(text)).matches(pattern)
    else:
        offset, line = 0, 1
        for hit in re.finditer(pattern, text, re.MULTILINE):
            line += text.count("\n", offset, hit.start())
            offset = hit.start()
            yield line


def _infer_pattern(code: str, context: str, language: str) -> str:
    if re.search(_WORKTREE, code, re.I):
        return "(?i)" + _WORKTREE
    if language in ("generic", "python"):
        source = _PythonSource(code)
        predicates = [f"ast:call:{name}:kwarg_true:shell" for name in _SUBPROCESS]
        predicates += [
            "ast:bare_except",
            "ast:except_pass",
            "ast:assert_false",
            "ast:call:yaml.load:missing_kwarg:Loader",
        ]
        predicates += [f"ast:call:{name}" for name in _BANNED]
        if re.search(r"hooks?|eager|module.level|top.level", context, re.I):
            predicates.append("ast:import:fractalpus")
        if re.search(
            r"creationflags|create_no_window|no.window|console|window flash",
            context,
            re.I,
        ):
            predicates.extend(
                f"ast:call:{name}:missing_kwarg:creationflags" for name in _SUBPROCESS
            )
        for predicate in predicates:
            if next(source.matches(predicate), None):
                return predicate
        # Don't turn a guarded call or corrected example into a literal ban.
        if any(name in source.calls for name in (*_SUBPROCESS, *_BANNED, "yaml.load")):
            return ""
    if _FORBIDDEN_TOKEN.fullmatch(code.strip()):
        return r"(?<!\w)" + re.escape(code.strip()) + r"(?!\w)"
    return ""


def _collapse_posix_parts(rest: str) -> list[str] | None:
    parts: list[str] = []
    for seg in rest.lstrip("/").split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(seg)
    return parts


def _normalize_single_glob(raw: Any, repo_root: Path | None = None) -> str | None:
    """Return a normalized repo-relative POSIX path/glob, or None if unresolved."""
    cleaned = _LINE_COL.sub(
        "",
        str(raw).strip().strip("`'\"").replace("\\", "/"),
    )
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or ".." in cleaned.split("/"):
        return None
    is_win_abs = bool(_WIN_ABS_RE.match(cleaned))
    is_posix_abs = cleaned.startswith("/")
    if is_win_abs or is_posix_abs:
        if repo_root is None or any(char in cleaned for char in "*?["):
            return None
        root_resolved = Path(repo_root).resolve(strict=False)
        root_posix = root_resolved.as_posix().rstrip("/")
        if is_win_abs and _WIN_ABS_RE.match(root_posix):
            if cleaned[:2].lower() != root_posix[:2].lower():
                return None
            parts = _collapse_posix_parts(cleaned[2:])
            root_parts = _collapse_posix_parts(root_posix[2:])
            if parts is None or root_parts is None or len(parts) < len(root_parts):
                return None
            if [p.lower() for p in parts[: len(root_parts)]] != [
                r.lower() for r in root_parts
            ]:
                return None
            rel_parts = parts[len(root_parts) :]
            return "/".join(rel_parts) if rel_parts else None
        if is_posix_abs and root_posix.startswith("/"):
            parts = _collapse_posix_parts(cleaned)
            root_parts = _collapse_posix_parts(root_posix)
            if (
                parts is None
                or root_parts is None
                or len(parts) < len(root_parts)
                or parts[: len(root_parts)] != root_parts
            ):
                return None
            rel_parts = parts[len(root_parts) :]
            return "/".join(rel_parts) if rel_parts else None
        try:
            rel = Path(cleaned).resolve(strict=False).relative_to(root_resolved)
        except ValueError:
            return None
        rel_str = rel.as_posix().lstrip("/")
        if not rel_str or rel_str == "." or ".." in rel_str.split("/"):
            return None
        return rel_str
    if ":" in cleaned:
        return None
    return cleaned


def _globs_with_status(
    finding: Mapping[str, Any], repo_root: Path | None = None
) -> tuple[list[str], bool]:
    paths = finding.get("affected_globs") or finding.get("affected_paths") or []
    if isinstance(paths, str):
        paths = [paths]
    result: list[str] = []
    unresolved = False
    for path in paths:
        rel = _normalize_single_glob(path, repo_root=repo_root)
        if rel is None:
            unresolved = True
            continue
        if rel not in result:
            result.append(rel)
    return sorted(result), not unresolved


def _globs(finding: Mapping[str, Any], repo_root: Path | None = None) -> list[str]:
    paths, _ = _globs_with_status(finding, repo_root=repo_root)
    return paths


def _resolve_finding_scope(
    finding: Mapping[str, Any], repo_root: Path | None = None
) -> tuple[list[str], bool]:
    title = str(finding.get("title") or "")
    reason = str(finding.get("reason") or finding.get("description") or "")
    # The harvester redacts out-of-repository paths before persisting findings.
    if any(
        "<REDACTED_PATH>" in value
        for value in (title, reason, str(finding.get("counterexample")))
    ):
        return [], False
    if finding.get("affected_globs") or finding.get("affected_paths"):
        return _globs_with_status(finding, repo_root=repo_root)
    context = _FENCE.sub("", f"{title}\n{reason}")
    inferred = _paths(context)
    if inferred:
        return _globs_with_status({"affected_paths": inferred}, repo_root=repo_root)
    # Unrecognized scope must never become an unrestricted rule.
    if _SCOPE_LABEL.search(context) or any(
        "/" in token or "\\" in token
        for token in _INLINE.findall(context)
        if not _CALL.search(token)
    ):
        return [], False
    return [], True


def _invalid_pattern(rule: Any) -> str:
    pattern = rule.pattern_or_ast_predicate
    if not pattern.strip():
        return "empty pattern"
    if rule.language not in (*_EXTENSIONS, "generic") or rule.severity not in (
        "P0",
        "P1",
    ):
        return "invalid language or severity"
    if rule.kind == "ast_predicate":
        if rule.language != "python" or not _PREDICATE.fullmatch(pattern):
            return "invalid Python AST predicate"
        if _has_self_package_import_inversion(pattern, rule.affected_globs):
            return "self-package ast:import inversion"
        return ""
    if rule.kind != "regex":
        return "unsupported rule kind"
    try:
        regex = re.compile(pattern, re.MULTILINE)
    except (re.error, OverflowError, RecursionError) as exc:
        return f"invalid regex: {exc}"
    # Ignore flags, classes, escapes and repeat counts when counting literal evidence.
    stripped = re.sub(r"\(\?[aiLmsux-]+\)|\\.|(?:\[[^]]*\])|\{\d+,?\d*\}", "", pattern)
    for branch in stripped.split("|"):
        literal = "".join(re.findall(r"\w+", branch))
        if len(literal) < 4 or literal.lower() in {
            "import",
            "return",
            "pass",
            "class",
            "else",
            "true",
            "false",
        }:
            return "overly broad regex"
    if regex.search("") or re.search(r"\([^()]*[+*][^()]*\)[+*]", pattern):
        return "empty match or nested repetition"
    return ""


@lru_cache(maxsize=4096)
def _glob_match(path: str, glob: str) -> bool:
    """Match path segments from the repository root. ** may span zero segments."""
    head, _, rest = glob.partition("/")
    name, _, tail = path.partition("/")
    if head == "**":
        return (
            not rest
            or _glob_match(path, rest)
            or bool(tail and _glob_match(tail, glob))
        )
    return fnmatchcase(name, head) and (
        not rest and not tail or bool(rest and tail and _glob_match(tail, rest))
    )
