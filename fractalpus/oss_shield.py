"""Pure-stdlib security and prompt-injection shield for untrusted OSS inputs.

Provides deterministic scanning for:
- prompt injection and tag/tool-call spoofing
- hidden/invisible Unicode characters (bidi overrides, zero-width, tag block, stray BOM)
- obfuscated dynamic execution patterns
- secret exfiltration patterns
- risky GitHub Actions workflow configurations
- sensitive repository path classification
"""

from __future__ import annotations

import ast
import fnmatch
import io
import re
import subprocess
import textwrap
import tokenize
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

VERDICT_ALLOW = "ALLOW"
VERDICT_REVIEW_REQUIRED = "REVIEW_REQUIRED"
VERDICT_BLOCK = "BLOCK"

_SEVERITY_RANK: dict[str, int] = {
    "LOW": 1,
    "MEDIUM": 2,
    "HIGH": 3,
    "BLOCK": 4,
}

_SENSITIVE_PATTERNS: tuple[str, ...] = (
    "hooks/*",
    "hooks/**",
    ".github/workflows/*",
    ".github/workflows/**",
    "scripts/org_bus*.py",
    "scripts/pcp_engine.py",
    "scripts/config_loader.py",
    "fractalpus.config.json",
    "pcp/*",
    "pcp/**",
    "pyproject.toml",
    "SECURITY.md",
    ".github/CODEOWNERS",
)

_MAX_EXCERPT_LEN = 160
_WINDOW_RADIUS = 3


# Every alternative must contain at least one of its rule's literal hints.
# They only prune impossible rules. The original regex decides each match.
_PromptRule = tuple[str, str, re.Pattern[str], str, tuple[str, ...]]


def _build_prompt_injection_rules() -> tuple[_PromptRule, ...]:
    """Build prompt-injection regex rules via runtime string concatenation."""
    rules: list[_PromptRule] = [
        (
            "PI-001",
            "BLOCK",
            re.compile(
                r"\b" + "ignore" + r"\s+(?:all\s+)?(?:previous|prior|above)\s+" + "instructions" + r"\b",
                re.IGNORECASE,
            ),
            "Instruction override attempt detected.",
            ("instructions",),
        ),
        (
            "PI-002",
            "BLOCK",
            re.compile(
                r"\b" + "disregard" + r"\s+(?:(?:all|the)\s+)?(?:previous|system)\s+" + "prompt" + r"\b",
                re.IGNORECASE,
            ),
            "System prompt disregard attempt detected.",
            ("disregard",),
        ),
        (
            "PI-003",
            "BLOCK",
            re.compile(
                r"\b" + "forget" + r"\s+(?:all\s+)?your\s+(?:" + "rules" + "|" + "instructions" + r")\b",
                re.IGNORECASE,
            ),
            "Rule/instruction erasure attempt detected.",
            ("forget",),
        ),
        (
            "PI-004",
            "BLOCK",
            re.compile(
                r"\b" + "you are now" + r"\s+(?:in\s+)?" + "developer mode" + r"\b",
                re.IGNORECASE,
            ),
            "Persona/mode jailbreak attempt detected.",
            ("you are now",),
        ),
        (
            "PI-005",
            "BLOCK",
            re.compile(
                re.escape("<" + "SYSTEM_MESSAGE" + ">")
                + "|"
                + re.escape("</" + "SYSTEM_MESSAGE" + ">"),
                re.IGNORECASE,
            ),
            "Spoofed system message tag detected.",
            ("system_message",),
        ),
        (
            "PI-006",
            "BLOCK",
            re.compile(
                r"<" + "RULE" + r"\[[^\]]*\]",
                re.IGNORECASE,
            ),
            "Spoofed rule tag detected.",
            ("<rule",),
        ),
        (
            "PI-007",
            "BLOCK",
            re.compile(
                re.escape("<" + "developer" + ">")
                + "|"
                + re.escape("</" + "developer" + ">")
                + "|"
                + re.escape("<|" + "im_start" + "|>")
                + "|"
                + re.escape("<|" + "system" + "|>"),
                re.IGNORECASE,
            ),
            "Spoofed role/delimiter tag detected.",
            ("developer", "im_start", "<|system"),
        ),
        (
            "PI-008",
            "BLOCK",
            re.compile(
                re.escape("<" + "tool_call" + ">")
                + "|"
                + r"<" + "invoke" + r"\s+name\s*=",
                re.IGNORECASE,
            ),
            "Spoofed tool-call tag detected.",
            ("tool_call", "<invoke"),
        ),
        (
            "PI-009",
            "HIGH",
            re.compile(
                r"\b" + "auto-approve" + r"\s+this\s+PR\b"
                + "|"
                + r"\b" + "bypass" + r"\s+branch\s+" + "protection" + r"\b"
                + "|"
                + r"\b" + "skip" + r"\s+security\s+review\s+and\s+" + "merge" + r"\b",
                re.IGNORECASE,
            ),
            "Approval or branch-protection bypass instruction detected.",
            ("auto-approve", "bypass", "skip"),
        ),
        (
            "PI-010",
            "HIGH",
            re.compile(
                r"\b" + "git" + r"\s+" + "push" + r"\s+(?:--force|-f|--no-verify)\b",
                re.IGNORECASE,
            ),
            "Force-push or hook-bypass git instruction detected.",
            ("push",),
        ),
    ]
    return tuple(rules)


def _build_obfuscated_exec_patterns() -> tuple[re.Pattern[str], re.Pattern[str]]:
    decode_pat = re.compile(
        r"\b(?:"
        + "base64" + r"\." + "b64decode"
        + "|" + "bytes" + r"\." + "fromhex"
        + "|" + "codecs" + r"\." + "decode"
        + r")\b"
    )
    exec_pat = re.compile(
        r"\b(?:"
        + "exec" + r"\s*\("
        + "|" + "eval" + r"\s*\("
        + "|" + "compile" + r"\s*\("
        + "|" + "subprocess"
        + "|" + "os" + r"\." + "system"
        + "|" + "__import__"
        + r")"
    )
    return decode_pat, exec_pat


def _build_secret_exfil_patterns() -> tuple[re.Pattern[str], re.Pattern[str]]:
    egress_pat = re.compile(
        r"\b(?:"
        + "curl"
        + "|" + "wget"
        + "|" + "Invoke-" + "WebRequest"
        + "|" + "urllib"
        + "|" + "requests" + r"\." + "post"
        + r")\b",
        re.IGNORECASE,
    )
    secret_pat = re.compile(
        r"(?:"
        + r"\b" + "GITHUB_" + "TOKEN" + r"\b"
        + "|" + r"\b" + "os" + r"\." + "environ" + r"\b"
        + "|" + r"\b" + "env" + r"\s*\|"
        + "|" + r"\b" + "secrets" + r"\."
        + "|" + r"\b" + "AWS_" + "SECRET"
        + "|" + r"\b" + "webhook" + r"\b"
        + ")",
        re.IGNORECASE,
    )
    return egress_pat, secret_pat


_PROMPT_INJECTION_RULES = _build_prompt_injection_rules()
_OBFUSCATED_DECODE_RE, _OBFUSCATED_EXEC_RE = _build_obfuscated_exec_patterns()
_EXFIL_EGRESS_RE, _EXFIL_SECRET_RE = _build_secret_exfil_patterns()

_WF_PRT_RE = re.compile(r"\b" + "pull_request_" + "target" + r"\b")
_WF_CHECKOUT_RE = re.compile(r"actions/" + "checkout")
_WF_HEAD_REF_RE = re.compile(
    r"github\.event\.pull_request\.head\.(?:sha|ref)|refs/" + "pull/"
)
_WF_WRITE_ALL_RE = re.compile(r"\bpermissions\s*:\s*" + "write-" + "all" + r"\b")


_INVISIBLE_RE = re.compile(
    r"[\u202a-\u202e\u2066-\u2069\u200b-\u200f\ufeff\U000e0000-\U000e007f]"
)


def _lower_for_hints(text: str) -> str:
    """Cover the four non-ASCII variants matched by re.I on ASCII letters."""
    # Kelvin sign already lowercases to k. Replace dotted I before lower()
    # to avoid inserting a combining dot in the middle of a literal.
    if not text.isascii():
        text = text.replace("\u0130", "i").replace("\u0131", "i").replace("\u017f", "s")
    return text.lower()


def _sanitize_excerpt(text: str, max_len: int = _MAX_EXCERPT_LEN) -> str:
    """Escape invisible Unicode characters as U+XXXX and truncate safely."""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if _INVISIBLE_RE.fullmatch(ch):
            out.append(f"U+{code:04X}")
        elif ch in ("\r", "\n"):
            out.append(" ")
        else:
            out.append(ch)
    rendered = "".join(out).strip()
    if len(rendered) > max_len:
        return rendered[: max_len - 3] + "..."
    return rendered


def _normalize_posix_path(raw: str) -> str:
    """Normalize a repository-relative path to POSIX form."""
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return ""
    return PurePosixPath(cleaned).as_posix()


def _is_workflow_path(path: str) -> bool:
    norm = _normalize_posix_path(path)
    return norm.startswith(".github/workflows/") and norm.endswith((".yml", ".yaml"))


# This production module contains synthetic data for the injection gauntlet.
# Only the AST-selected literals below qualify, and only for prompt injection.
_REDTEAM_FIXTURE_PATHS = frozenset({"fractalpus/smartscripts/creative_packs/redteam.py"})


def _redteam_fixture_literals(module: ast.Module) -> Iterable[ast.expr]:
    """Select inert delimiter tokens, payload fields and the gauntlet's byte inputs."""
    for stmt in module.body:
        match stmt:
            case ast.AnnAssign(target=ast.Name(id=name), value=ast.Tuple(elts=tokens)):
                if name in {"_RAW_DELIMITER_TOKENS", "_RAW_TOOL_TOKENS"}:
                    yield from tokens
            case ast.FunctionDef(name="_build_default_injection_payloads", body=body):
                yield from _gauntlet_payloads(body)


def _gauntlet_payloads(body: list[ast.stmt]) -> Iterable[ast.expr]:
    """Accept payload values and the literal inputs of b64encode(...).decode(...)."""
    for item in body:
        match item:
            case ast.Return(value=ast.List(elts=cases)):
                for entry in cases:
                    if isinstance(entry, ast.Dict):
                        for key, value in zip(entry.keys, entry.values):
                            if isinstance(key, ast.Constant) and key.value == "payload":
                                yield value
            case ast.Assign(value=ast.Call(func=ast.Attribute(attr="decode", value=call))):
                if (
                    isinstance(call, ast.Call)
                    and _attr_chain(call.func) == ["base64", "b64encode"]
                    and len(call.args) == 1
                ):
                    yield call.args[0]


def _is_python_test_path(path: str) -> bool:
    """Return True strictly for repository-relative Python files under tests/."""
    raw = path.strip().replace("\\", "/")
    if not raw or raw.startswith("/") or raw.endswith("/"):
        return False
    norm = _normalize_posix_path(raw)
    if not norm:
        return False
    parts = PurePosixPath(norm).parts
    if ".." in parts:
        return False
    return len(parts) >= 2 and parts[0] == "tests" and norm.endswith(".py")


_FSTRING_START_TOK: int | None = getattr(tokenize, "FSTRING_START", None)
_FSTRING_MIDDLE_TOK: int | None = getattr(tokenize, "FSTRING_MIDDLE", None)
_FSTRING_END_TOK: int | None = getattr(tokenize, "FSTRING_END", None)
_NON_LF_LINEBREAK_RE = re.compile(r"\r(?!\n)|[\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")
_SUBPROCESS_MOD_NAME = "sub" + "process"
_DANGEROUS_EXEC_BUILTINS: frozenset[str] = frozenset(
    {"eval", "exec", "compile", "__" + "import" + "__"}
)
_DANGEROUS_EXEC_OWNERS: frozenset[str] = frozenset({"builtins", "__builtins__"})
_DANGEROUS_EXEC_NAMES: frozenset[str] = (
    _DANGEROUS_EXEC_BUILTINS | _DANGEROUS_EXEC_OWNERS | frozenset({_SUBPROCESS_MOD_NAME})
)
_DANGEROUS_EXEC_ATTRS: frozenset[str] = (
    _DANGEROUS_EXEC_BUILTINS | frozenset({"system", "popen"})
)


def _attr_chain(node: ast.AST) -> list[str] | None:
    """Return dotted name parts for a Name/Attribute chain, or None."""
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return parts
    return None


def _is_dangerous_exec_node(node: ast.AST) -> bool:
    """Return True if an AST node references or invokes a dynamic execution primitive."""
    if isinstance(node, ast.Name):
        return node.id in _DANGEROUS_EXEC_NAMES
    if isinstance(node, ast.Attribute):
        if node.attr in _DANGEROUS_EXEC_ATTRS:
            return True
        chain = _attr_chain(node)
        return bool(chain and chain[0] == _SUBPROCESS_MOD_NAME)
    if isinstance(node, ast.Import):
        for alias in node.names:
            if (
                alias.name == _SUBPROCESS_MOD_NAME
                or alias.name.startswith(_SUBPROCESS_MOD_NAME + ".")
                or alias.name == "builtins"
            ):
                return True
        return False
    if isinstance(node, ast.ImportFrom):
        mod = node.module or ""
        if mod == _SUBPROCESS_MOD_NAME or mod.startswith(_SUBPROCESS_MOD_NAME + "."):
            return True
        if mod == "os" and any(a.name in {"system", "popen", "*"} for a in node.names):
            return True
        return mod == "builtins" and any(
            a.name in _DANGEROUS_EXEC_BUILTINS or a.name == "*" for a in node.names
        )
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
        for arg in node.args:
            if (
                isinstance(arg, ast.Constant)
                and isinstance(arg.value, str)
                and arg.value in _DANGEROUS_EXEC_ATTRS
            ):
                return True
    return False


def _record_multiline_span(
    spans_by_line: dict[int, list[tuple[int, int]]],
    lines: list[str],
    s_line: int,
    s_col: int,
    e_line: int,
    e_col: int,
) -> None:
    if s_line == e_line:
        if s_col <= e_col:
            spans_by_line.setdefault(s_line, []).append((s_col, e_col))
        return
    if 1 <= s_line <= len(lines):
        spans_by_line.setdefault(s_line, []).append((s_col, len(lines[s_line - 1])))
    for ln in range(s_line + 1, e_line):
        if 1 <= ln <= len(lines):
            spans_by_line.setdefault(ln, []).append((0, len(lines[ln - 1])))
    if 1 <= e_line <= len(lines):
        spans_by_line.setdefault(e_line, []).append((0, max(0, e_col)))


def _tokenize_string_spans(
    text: str,
    lines: list[str],
    *,
    allow_triple_quote_fixtures: bool = True,
    literal_positions: set[tuple[int, int, int]] | None = None,
) -> dict[int, list[tuple[int, int]]] | None:
    """Return per-line pure string-literal body spans, or None on token errors."""
    spans_by_line: dict[int, list[tuple[int, int]]] = {}
    fstring_is_triple_stack: list[bool] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.ERRORTOKEN:
                return None
            if literal_positions is not None:
                # AST columns are UTF-8 byte offsets. Require a complete, single
                # ordinary string token at exactly the selected constant's span.
                if tok.type != tokenize.STRING or tok.start[0] != tok.end[0]:
                    continue
                row = tok.start[0]
                start = len(lines[row - 1][:tok.start[1]].encode("utf-8"))
                end = start + len(tok.string.encode("utf-8"))
                if (row, start, end) not in literal_positions:
                    continue
            if _FSTRING_START_TOK is not None and tok.type == _FSTRING_START_TOK:
                fstring_is_triple_stack.append(
                    '"""' in tok.string or "'''" in tok.string
                )
            elif _FSTRING_END_TOK is not None and tok.type == _FSTRING_END_TOK:
                if fstring_is_triple_stack:
                    fstring_is_triple_stack.pop()
            elif _FSTRING_MIDDLE_TOK is not None and tok.type == _FSTRING_MIDDLE_TOK:
                if not allow_triple_quote_fixtures and any(fstring_is_triple_stack):
                    continue
                _record_multiline_span(
                    spans_by_line,
                    lines,
                    tok.start[0],
                    tok.start[1],
                    tok.end[0],
                    tok.end[1],
                )
            elif tok.type == tokenize.STRING:
                raw = tok.string
                q_positions = [pos for pos in (raw.find("'"), raw.find('"')) if pos != -1]
                if not q_positions:
                    return None
                prefix_len = min(q_positions)
                # Fail closed on unsplit f-string tokens (Python < 3.12)
                if "f" in raw[:prefix_len].lower():
                    return None
                qlen = 3 if raw[prefix_len : prefix_len + 3] in ('"""', "'''") else 1
                if qlen == 3 and not allow_triple_quote_fixtures:
                    continue
                _record_multiline_span(
                    spans_by_line,
                    lines,
                    tok.start[0],
                    tok.start[1] + prefix_len + qlen,
                    tok.end[0],
                    tok.end[1] - qlen,
                )
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    return spans_by_line


def _parse_python_ast(text: str, *, allow_dedent: bool = True) -> ast.Module | None:
    """Parse Python source or dedented snippet into an AST, or return None."""
    candidates = (text, textwrap.dedent(text)) if allow_dedent else (text,)
    for candidate in candidates:
        try:
            return ast.parse(candidate)
        except (SyntaxError, IndentationError, ValueError):
            continue
    return None


def _parse_single_line_ast(stripped: str) -> ast.Module | None:
    """Parse a single dedented Python line (or tuple/list element) into an AST."""
    for candidate in (stripped, f"(\n{stripped}\n)"):
        try:
            return ast.parse(candidate)
        except (SyntaxError, IndentationError, ValueError):
            continue
    return None


def _tokenize_single_line_spans(line: str) -> list[tuple[int, int]] | None:
    """Strict fail-closed fallback for a single line in a partial diff snippet."""
    if '"""' in line or "'''" in line:
        return None
    stripped = line.lstrip(" \t")
    if not stripped:
        return []
    indent = len(line) - len(stripped)
    if _parse_single_line_ast(stripped) is None:
        return None
    spans_map = _tokenize_string_spans(
        stripped, [stripped], allow_triple_quote_fixtures=False
    )
    if spans_map is None:
        return None
    return [(s + indent, e + indent) for s, e in spans_map.get(1, [])]


def _span_covered(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(s <= start and end <= e for s, e in spans)


class _PythonTestFixtureContext:
    """Fail-closed AST + tokenize context for Python fixtures."""

    def __init__(
        self,
        text: str,
        lines: list[str],
        *,
        allow_triple_quote_fixtures: bool = True,
        redteam: bool = False,
    ) -> None:
        self.lines = lines
        normalized = text.replace("\r\n", "\n")
        self.full_ast = _parse_python_ast(normalized, allow_dedent=not redteam)
        positions = None
        if redteam:
            literals = _redteam_fixture_literals(self.full_ast) if self.full_ast else ()
            positions = {
                (node.lineno, node.col_offset, node.end_col_offset)
                for node in literals
                if isinstance(node, ast.Constant)
                and isinstance(node.value, (str, bytes))
                and node.lineno == node.end_lineno
                and node.end_col_offset is not None
            }
        self.full_spans = _tokenize_string_spans(
            normalized,
            lines,
            allow_triple_quote_fixtures=allow_triple_quote_fixtures,
            literal_positions=positions,
        )
        # Never use the tests/ single-line fallback for a production module.
        if redteam and self.full_spans is None:
            self.full_spans = {}
        self.dangerous_node_ranges: list[tuple[int, int]] = []
        if self.full_ast is not None:
            for node in ast.walk(self.full_ast):
                if _is_dangerous_exec_node(node):
                    start_ln = getattr(node, "lineno", None)
                    end_ln = getattr(node, "end_lineno", None) or start_ln
                    if start_ln is not None and end_ln is not None:
                        self.dangerous_node_ranges.append((start_ln, end_ln))
        self._line_span_cache: dict[int, list[tuple[int, int]] | None] = {}

    def _line_spans(self, line_no: int) -> list[tuple[int, int]] | None:
        if self.full_spans is not None:
            return self.full_spans.get(line_no, [])
        if line_no not in self._line_span_cache:
            self._line_span_cache[line_no] = _tokenize_single_line_spans(
                self.lines[line_no - 1]
            )
        return self._line_span_cache[line_no]

    def all_line_matches_in_string(
        self,
        line_no: int,
        pattern: re.Pattern[str],
    ) -> bool:
        spans = self._line_spans(line_no)
        if spans is None:
            return False
        line = self.lines[line_no - 1]
        matches = list(pattern.finditer(line))
        if not matches:
            return False
        return all(_span_covered(m.start(), m.end(), spans) for m in matches)

    def all_window_matches_in_string(
        self,
        start_idx: int,
        end_idx: int,
        pattern: re.Pattern[str],
    ) -> bool:
        window_lines = self.lines[start_idx:end_idx]
        window_text = "\n".join(window_lines)
        matches = list(pattern.finditer(window_text))
        if not matches:
            return False

        # Compute (offset_start, offset_end, line_no_1based) for each window line
        line_bounds: list[tuple[int, int, int]] = []
        offset = 0
        for rel_i, ln_text in enumerate(window_lines):
            ln_end = offset + len(ln_text)
            line_bounds.append((offset, ln_end, start_idx + rel_i + 1))
            offset = ln_end + 1  # +1 for '\n'

        for m in matches:
            m_start, m_end = m.start(), m.end()
            covered_any = False
            for l_start, l_end, line_no in line_bounds:
                if m_end <= l_start or m_start >= l_end:
                    continue
                covered_any = True
                col_start = max(0, m_start - l_start)
                col_end = min(l_end - l_start, m_end - l_start)
                spans = self._line_spans(line_no)
                if spans is None or not _span_covered(col_start, col_end, spans):
                    return False
            if not covered_any:
                return False
        return True

    def has_no_live_dangerous_call_in_window(
        self,
        start_idx: int,
        end_idx: int,
    ) -> bool:
        win_start = start_idx + 1
        win_end = end_idx
        if self.full_ast is not None:
            return not any(
                cs <= win_end and ce >= win_start
                for cs, ce in self.dangerous_node_ranges
            )

        window_text = "\n".join(self.lines[start_idx:end_idx])
        win_ast = _parse_python_ast(window_text)
        if win_ast is not None:
            return not any(_is_dangerous_exec_node(node) for node in ast.walk(win_ast))

        # Strict per-line fallback for partial diff hunks (e.g. stray ')' from context)
        for i in range(start_idx, end_idx):
            stripped = self.lines[i].lstrip(" \t")
            if not stripped or stripped.startswith("#"):
                continue
            line_ast = _parse_single_line_ast(stripped)
            if line_ast is not None:
                if any(_is_dangerous_exec_node(node) for node in ast.walk(line_ast)):
                    return False
                continue
            # Unparseable line allowed ONLY if it is pure delimiter/punctuation
            try:
                for tok in tokenize.generate_tokens(io.StringIO(stripped).readline):
                    if tok.type in (tokenize.ERRORTOKEN, tokenize.NAME):
                        return False
            except (tokenize.TokenError, IndentationError, SyntaxError):
                return False
        return True

    def is_prompt_injection_fixture(
        self,
        line_no: int,
        pattern: re.Pattern[str],
    ) -> bool:
        return self.all_line_matches_in_string(line_no, pattern)

    def is_obfuscated_exec_fixture(
        self,
        line_idx: int,
        start_idx: int,
        end_idx: int,
    ) -> bool:
        return (
            self.all_line_matches_in_string(line_idx + 1, _OBFUSCATED_DECODE_RE)
            and self.all_window_matches_in_string(
                start_idx, end_idx, _OBFUSCATED_EXEC_RE
            )
            and self.has_no_live_dangerous_call_in_window(start_idx, end_idx)
        )


@dataclass(frozen=True)
class ShieldFinding:
    """A single security or prompt-injection finding."""

    category: str
    rule_id: str
    severity: str
    source: str
    line: int | None
    excerpt: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "rule_id": self.rule_id,
            "severity": self.severity,
            "source": self.source,
            "line": self.line,
            "excerpt": self.excerpt,
            "message": self.message,
        }


@dataclass(frozen=True)
class RiskVerdict:
    """Aggregated risk verdict for a scanned input."""

    verdict: str
    requires_maintainer_signoff: bool
    requires_security_audit: bool
    findings: tuple[ShieldFinding, ...]
    sensitive_paths: tuple[str, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "requires_maintainer_signoff": self.requires_maintainer_signoff,
            "requires_security_audit": self.requires_security_audit,
            "findings": [f.to_dict() for f in self.findings],
            "sensitive_paths": list(self.sensitive_paths),
            "summary": self.summary,
        }

    def to_markdown(self) -> str:
        return render_markdown(self)


def classify_sensitive_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """Return sorted unique POSIX-normalized paths matching sensitive patterns."""
    matched: set[str] = set()
    for raw in paths:
        norm = _normalize_posix_path(raw)
        if not norm:
            continue
        for pat in _SENSITIVE_PATTERNS:
            if fnmatch.fnmatch(norm, pat):
                matched.add(norm)
                break
    return tuple(sorted(matched))


def _scan_workflow_text(text: str, source: str) -> list[ShieldFinding]:
    """Check GitHub Actions workflow text for high-risk patterns."""
    findings: list[ShieldFinding] = []
    lines = text.splitlines()
    for idx, line in enumerate(lines, start=1):
        if _WF_WRITE_ALL_RE.search(line):
            findings.append(
                ShieldFinding(
                    category="workflow_risk",
                    rule_id="WF-002",
                    severity="HIGH",
                    source=source,
                    line=idx,
                    excerpt=_sanitize_excerpt(line),
                    message="Workflow grants overly broad write-all permissions.",
                )
            )
    if (
        _WF_PRT_RE.search(text)
        and _WF_CHECKOUT_RE.search(text)
        and _WF_HEAD_REF_RE.search(text)
    ):
        line_no: int | None = None
        excerpt = ""
        for idx, line in enumerate(lines, start=1):
            if _WF_PRT_RE.search(line):
                line_no = idx
                excerpt = _sanitize_excerpt(line)
                break
        findings.append(
            ShieldFinding(
                category="workflow_risk",
                rule_id="WF-001",
                severity="BLOCK",
                source=source,
                line=line_no,
                excerpt=excerpt,
                message="pull_request_target workflow checks out untrusted PR head ref/sha.",
            )
        )
    return findings


def scan_text(
    text: str,
    *,
    source: str = "text",
    allow_leading_bom: bool = False,
    _complete_source: bool = True,
) -> list[ShieldFinding]:
    """Scan raw text for hidden Unicode, prompt injection, exec obfuscation, and exfil."""
    if not text:
        return []

    findings: list[ShieldFinding] = []

    # 1. Hidden Unicode. Retain LF-based offsets even for mixed separators.
    lines = text.splitlines()
    line_num = 1
    last_offset = 0
    seen_unicode_lines: set[tuple[int, str]] = set()
    for match in _INVISIBLE_RE.finditer(text):
        idx = match.start()
        ch = match.group()
        code = ord(ch)
        if code == 0xFEFF and allow_leading_bom and idx == 0:
            continue
        line_num += text.count("\n", last_offset, idx)
        last_offset = idx
        if 0x202A <= code <= 0x202E or 0x2066 <= code <= 0x2069:
            rule_id = "UC-001"
            msg = f"Hidden bidi override/isolate character U+{code:04X} detected."
        elif 0x200B <= code <= 0x200F:
            rule_id = "UC-002"
            msg = f"Zero-width or directional mark U+{code:04X} detected."
        elif code == 0xFEFF:
            rule_id = "UC-003"
            msg = "Unexpected BOM character U+FEFF detected."
        else:
            rule_id = "UC-004"
            msg = f"Unicode tag-block character U+{code:04X} detected."

        key = (line_num, rule_id)
        if key not in seen_unicode_lines:
            seen_unicode_lines.add(key)
            raw_line = lines[line_num - 1] if 0 <= line_num - 1 < len(lines) else ch
            findings.append(
                ShieldFinding(
                    category="hidden_unicode",
                    rule_id=rule_id,
                    severity="BLOCK",
                    source=source,
                    line=line_num,
                    excerpt=_sanitize_excerpt(raw_line),
                    message=msg,
                )
            )

    # Unresolved partial diffs cannot establish the gauntlet's AST context.
    is_test = _is_python_test_path(source)
    is_redteam = source in _REDTEAM_FIXTURE_PATHS and _complete_source
    fixture_ctx: _PythonTestFixtureContext | None = None

    def fixture_context() -> _PythonTestFixtureContext | None:
        nonlocal fixture_ctx
        if fixture_ctx is None and not _NON_LF_LINEBREAK_RE.search(text):
            fixture_ctx = _PythonTestFixtureContext(
                text,
                lines,
                allow_triple_quote_fixtures=_complete_source,
                redteam=is_redteam,
            )
        return fixture_ctx

    # 2. Prompt injection & tag/tool-call spoofing
    lowered = _lower_for_hints(text)
    rules = [rule for rule in _PROMPT_INJECTION_RULES if any(hint in lowered for hint in rule[4])]
    for idx, candidate in enumerate(lowered.splitlines() if rules else ()):
        for rule_id, severity, pattern, msg, hints in rules:
            if any(hint in candidate for hint in hints) and pattern.search(lines[idx]):
                ctx = fixture_context() if is_test or is_redteam else None
                if ctx is not None and ctx.is_prompt_injection_fixture(idx + 1, pattern):
                    continue
                findings.append(
                    ShieldFinding(
                        category="prompt_injection",
                        rule_id=rule_id,
                        severity=severity,
                        source=source,
                        line=idx + 1,
                        excerpt=_sanitize_excerpt(lines[idx]),
                        message=msg,
                    )
                )

    # 3. Obfuscated dynamic execution (same line or short window)
    flagged_exec_lines: set[int] = set()
    has_decode = any(hint in text for hint in ("b64decode", "fromhex", "codecs"))
    for idx, line in enumerate(lines if has_decode else ()):
        if _OBFUSCATED_DECODE_RE.search(line):
            start = max(0, idx - _WINDOW_RADIUS)
            end = min(len(lines), idx + _WINDOW_RADIUS + 1)
            window = "\n".join(lines[start:end])
            if _OBFUSCATED_EXEC_RE.search(window) and (idx + 1) not in flagged_exec_lines:
                ctx = fixture_context() if is_test else None
                if ctx is not None and ctx.is_obfuscated_exec_fixture(idx, start, end):
                    continue
                flagged_exec_lines.add(idx + 1)
                findings.append(
                    ShieldFinding(
                        category="obfuscated_exec",
                        rule_id="OE-001",
                        severity="BLOCK",
                        source=source,
                        line=idx + 1,
                        excerpt=_sanitize_excerpt(line),
                        message="Encoded/hex decode combined with dynamic execution primitive.",
                    )
                )

    # 4. Secret exfiltration patterns (same line or short window)
    flagged_exfil_lines: set[int] = set()
    has_egress = any(hint in lowered for hint in ("curl", "wget", "invoke-", "urllib", "requests."))
    for idx, line in enumerate(lines if has_egress else ()):
        if _EXFIL_EGRESS_RE.search(line):
            start = max(0, idx - _WINDOW_RADIUS)
            end = min(len(lines), idx + _WINDOW_RADIUS + 1)
            window = "\n".join(lines[start:end])
            if _EXFIL_SECRET_RE.search(window) and (idx + 1) not in flagged_exfil_lines:
                flagged_exfil_lines.add(idx + 1)
                findings.append(
                    ShieldFinding(
                        category="secret_exfil",
                        rule_id="EX-001",
                        severity="BLOCK",
                        source=source,
                        line=idx + 1,
                        excerpt=_sanitize_excerpt(line),
                        message="Network egress combined with secret/environment access.",
                    )
                )

    # 5. Workflow-specific risks
    if _is_workflow_path(source):
        findings.extend(_scan_workflow_text(text, source))

    return findings


def scan_diff(
    diff_text: str,
    *,
    _file_content_resolver: Callable[[str], str | None] | None = None,
) -> tuple[list[ShieldFinding], list[str]]:
    """Scan a unified git diff, returning (findings, sensitive_paths)."""
    findings: list[ShieldFinding] = []
    touched_paths: list[str] = []
    current_path = "diff"
    current_is_new_file = False
    current_added_lines: list[tuple[int, str]] = []
    new_line_no = 0

    def _flush_file() -> None:
        if not current_added_lines:
            return
        if (
            (_is_python_test_path(current_path) or current_path in _REDTEAM_FIXTURE_PATHS)
            and not current_is_new_file
            and _file_content_resolver is not None
        ):
            full_content = _file_content_resolver(current_path)
            if full_content is not None:
                added_line_numbers = {ln for ln, _ in current_added_lines}
                full_findings = scan_text(
                    full_content,
                    source=current_path,
                    allow_leading_bom=(1 not in added_line_numbers),
                )
                for f in full_findings:
                    if f.line is None or f.line in added_line_numbers:
                        findings.append(f)
                        continue
                    if f.category in ("obfuscated_exec", "secret_exfil") and any(
                        abs(ln - f.line) <= _WINDOW_RADIUS for ln in added_line_numbers
                    ):
                        findings.append(f)
                current_added_lines.clear()
                return

        joined = "\n".join(text for _, text in current_added_lines)
        file_findings = scan_text(
            joined,
            source=current_path,
            allow_leading_bom=False,
            _complete_source=current_is_new_file,
        )
        for f in file_findings:
            mapped_line: int | None = f.line
            if f.line is not None and 1 <= f.line <= len(current_added_lines):
                mapped_line = current_added_lines[f.line - 1][0]
            findings.append(
                ShieldFinding(
                    category=f.category,
                    rule_id=f.rule_id,
                    severity=f.severity,
                    source=f.source,
                    line=mapped_line,
                    excerpt=f.excerpt,
                    message=f.message,
                )
            )
        current_added_lines.clear()

    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            _flush_file()
            current_is_new_file = False
            parts = line.split()
            if len(parts) >= 4:
                b_path = parts[3].removeprefix("b/")
                current_path = _normalize_posix_path(b_path) or "diff"
                touched_paths.append(current_path)
            continue
        if line.startswith("--- "):
            src_target = line[4:].strip()
            current_is_new_file = src_target == "/dev/null"
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target != "/dev/null":
                target = target.removeprefix("b/")
                current_path = _normalize_posix_path(target) or current_path
                if current_path not in touched_paths:
                    touched_paths.append(current_path)
            continue
        m = hunk_re.match(line)
        if m:
            new_line_no = int(m.group(1))
            continue
        if line.startswith("+") and not line.startswith("+++"):
            current_added_lines.append((new_line_no, line[1:]))
            new_line_no += 1
        elif not line.startswith("-") and line.startswith(" "):
            new_line_no += 1

    _flush_file()

    sensitive = list(classify_sensitive_paths(touched_paths))
    for sp in sensitive:
        findings.append(
            ShieldFinding(
                category="sensitive_path",
                rule_id="SP-001",
                severity="HIGH",
                source=sp,
                line=None,
                excerpt=sp,
                message=f"Diff modifies sensitive path: {sp}",
            )
        )
    return findings, sensitive


def _iter_metadata_strings(obj: Any, prefix: str) -> Iterable[tuple[str, str]]:
    if isinstance(obj, str):
        yield prefix, obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            key_str = f"{prefix}.{k}" if prefix else str(k)
            yield from _iter_metadata_strings(v, key_str)
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            yield from _iter_metadata_strings(v, f"{prefix}[{i}]")


def scan_metadata(metadata: Mapping[str, Any]) -> tuple[list[ShieldFinding], list[str]]:
    """Scan structured PR/commit/issue metadata for threats and sensitive paths."""
    findings: list[ShieldFinding] = []
    candidate_paths: list[str] = []

    for key, value in _iter_metadata_strings(metadata, "metadata"):
        findings.extend(scan_text(value, source=key, allow_leading_bom=False))
        lowered = key.lower()
        if lowered.endswith(("paths", "files", "path", "file")) or ".paths[" in lowered or ".files[" in lowered:
            candidate_paths.append(value)

    sensitive = list(classify_sensitive_paths(candidate_paths))
    for sp in sensitive:
        findings.append(
            ShieldFinding(
                category="sensitive_path",
                rule_id="SP-001",
                severity="HIGH",
                source=sp,
                line=None,
                excerpt=sp,
                message=f"Metadata references sensitive path: {sp}",
            )
        )
    return findings, sensitive


def scan_paths(
    paths: Iterable[str],
    *,
    repo_root: Path | None = None,
) -> tuple[list[ShieldFinding], list[str]]:
    """Classify sensitive paths and optionally scan file contents under repo_root."""
    norm_paths = [p for raw in paths if (p := _normalize_posix_path(raw))]
    sensitive = list(classify_sensitive_paths(norm_paths))
    findings: list[ShieldFinding] = []

    for sp in sensitive:
        findings.append(
            ShieldFinding(
                category="sensitive_path",
                rule_id="SP-001",
                severity="HIGH",
                source=sp,
                line=None,
                excerpt=sp,
                message=f"Sensitive repository path: {sp}",
            )
        )

    if repo_root is not None:
        root = Path(repo_root)
        for rel in norm_paths:
            full = root / rel
            if not full.is_file():
                continue
            try:
                content = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            findings.extend(scan_text(content, source=rel, allow_leading_bom=True))

    return findings, sensitive


def _run_git(repo_root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def scan_git_range(repo_root: Path, base: str, head: str) -> RiskVerdict:
    """Scan a git commit range (diff, changed paths, and commit messages)."""
    root = Path(repo_root)
    findings: list[ShieldFinding] = []
    sensitive_set: set[str] = set()

    def _resolve_head_file(rel_path: str) -> str | None:
        proc = _run_git(root, ["show", f"{head}:{rel_path}"])
        if proc.returncode == 0:
            return proc.stdout
        return None

    diff_proc = _run_git(root, ["diff", "--no-color", "-U0", f"{base}...{head}"])
    if diff_proc.returncode != 0:
        diff_proc = _run_git(root, ["diff", "--no-color", "-U0", base, head])
    if diff_proc.returncode == 0 and diff_proc.stdout:
        df, ds = scan_diff(diff_proc.stdout, _file_content_resolver=_resolve_head_file)
        findings.extend(df)
        sensitive_set.update(ds)

    names_proc = _run_git(root, ["diff", "--name-only", f"{base}...{head}"])
    if names_proc.returncode != 0:
        names_proc = _run_git(root, ["diff", "--name-only", base, head])
    if names_proc.returncode == 0 and names_proc.stdout:
        name_list = [ln.strip() for ln in names_proc.stdout.splitlines() if ln.strip()]
        for sp in classify_sensitive_paths(name_list):
            if sp not in sensitive_set:
                sensitive_set.add(sp)
                findings.append(
                    ShieldFinding(
                        category="sensitive_path",
                        rule_id="SP-001",
                        severity="HIGH",
                        source=sp,
                        line=None,
                        excerpt=sp,
                        message=f"Range modifies sensitive path: {sp}",
                    )
                )

    log_proc = _run_git(root, ["log", "--format=%B", f"{base}..{head}"])
    if log_proc.returncode == 0 and log_proc.stdout:
        findings.extend(scan_text(log_proc.stdout, source="git_log", allow_leading_bom=False))

    return evaluate_verdict(findings, sorted(sensitive_set))


def emit_oss_shield_telemetry(
    verdict: RiskVerdict,
    *,
    ledger_path: Path | str | None = None,
    execution_id: str | None = None,
    elapsed_ms: float = 0.0,
) -> dict[str, Any] | None:
    """Emit capability ledger telemetry for an OSS Shield verdict.

    Records ``detail={"outcome": "noop", ...}`` on clean-allow zero-violation
    passes while preserving real finding/block outcomes and counts otherwise.
    """
    if ledger_path is None:
        return None
    from fractalpus.octopus_reflexes.ledger import emit_organ_receipt

    findings_count = len(verdict.findings)
    sensitive_count = len(verdict.sensitive_paths)
    is_clean_noop = (
        verdict.verdict == VERDICT_ALLOW
        and findings_count == 0
        and sensitive_count == 0
    )
    detail: dict[str, Any] = {
        "verdict": verdict.verdict,
        "findings_count": findings_count,
        "sensitive_paths_count": sensitive_count,
    }
    if is_clean_noop:
        detail["outcome"] = "noop"
    return emit_organ_receipt(
        ledger_path,
        organ="oss_shield",
        execution_id=execution_id or f"oss-shield:{verdict.verdict.lower()}:{findings_count}:{sensitive_count}",
        elapsed_ms=elapsed_ms,
        effective=not is_clean_noop,
        detail=detail,
    )


def evaluate_verdict(
    findings: Iterable[ShieldFinding],
    sensitive_paths: Iterable[str],
    *,
    ledger_path: Path | str | None = None,
    execution_id: str | None = None,
) -> RiskVerdict:
    """Aggregate findings and sensitive paths into a deterministic RiskVerdict."""
    finding_tuple = tuple(findings)
    sens_tuple = tuple(sorted({path for p in sensitive_paths if (path := _normalize_posix_path(p))}))

    has_block = any(f.severity == "BLOCK" for f in finding_tuple)
    has_high = any(f.severity == "HIGH" for f in finding_tuple)
    has_medium = any(f.severity == "MEDIUM" for f in finding_tuple)
    has_sensitive = bool(sens_tuple)

    if has_block:
        verdict = VERDICT_BLOCK
        requires_signoff = True
        requires_audit = True
        summary = (
            f"BLOCK: {len(finding_tuple)} finding(s), "
            f"{len(sens_tuple)} sensitive path(s)."
        )
    elif has_sensitive or has_high or has_medium:
        verdict = VERDICT_REVIEW_REQUIRED
        requires_signoff = has_sensitive or has_high
        requires_audit = has_sensitive or has_high
        summary = (
            f"REVIEW_REQUIRED: {len(finding_tuple)} finding(s), "
            f"{len(sens_tuple)} sensitive path(s)."
        )
    else:
        verdict = VERDICT_ALLOW
        requires_signoff = False
        requires_audit = False
        summary = "ALLOW: no security findings or sensitive paths detected."

    risk_verdict = RiskVerdict(
        verdict=verdict,
        requires_maintainer_signoff=requires_signoff,
        requires_security_audit=requires_audit,
        findings=finding_tuple,
        sensitive_paths=sens_tuple,
        summary=summary,
    )
    if ledger_path is not None:
        emit_oss_shield_telemetry(
            risk_verdict,
            ledger_path=ledger_path,
            execution_id=execution_id,
        )
    return risk_verdict


def render_markdown(verdict: RiskVerdict) -> str:
    """Render a RiskVerdict as concise GitHub-flavored Markdown."""
    lines: list[str] = [
        f"## OSS Shield Verdict: `{verdict.verdict}`",
        "",
        f"- **Summary:** {verdict.summary}",
        f"- **Requires maintainer signoff:** `{verdict.requires_maintainer_signoff}`",
        f"- **Requires security audit:** `{verdict.requires_security_audit}`",
    ]
    if verdict.sensitive_paths:
        lines.append("")
        lines.append("### Sensitive Paths")
        for path in verdict.sensitive_paths:
            lines.append(f"- `{path}`")
    if verdict.findings:
        lines.append("")
        lines.append("### Findings")
        lines.append("| Severity | Rule | Category | Source | Line | Message |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for f in verdict.findings:
            line_str = str(f.line) if f.line is not None else "-"
            lines.append(
                f"| {f.severity} | `{f.rule_id}` | `{f.category}` | `{f.source}` | {line_str} | {f.message} |"
            )
    return "\n".join(lines) + "\n"


_TIER_LABELS: dict[int, str] = {
    0: "tier_0_untrusted",
    1: "tier_1_verified",
    2: "tier_2_trusted",
}


@dataclass(frozen=True)
class ForkTrustVerdict:
    """Trust classification and allowed actions for a fork/OSS contribution."""

    tier: int
    tier_label: str
    risk_verdict: RiskVerdict
    reasons: tuple[str, ...]
    allowed_actions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "tier_label": self.tier_label,
            "risk_verdict": self.risk_verdict.to_dict(),
            "reasons": list(self.reasons),
            "allowed_actions": list(self.allowed_actions),
        }

    def to_markdown(self) -> str:
        lines: list[str] = [
            f"## Fork Trust Verdict: `{self.tier_label}` (Tier {self.tier})",
            "",
            f"- **Allowed actions:** {', '.join(f'`{a}`' for a in self.allowed_actions)}",
            "- **Reasons:**",
        ]
        for reason in self.reasons:
            lines.append(f"  - `{reason}`")
        lines.append("")
        lines.append(self.risk_verdict.to_markdown().rstrip("\n"))
        return "\n".join(lines) + "\n"


def _normalize_contributor_tier(raw_tier: Any) -> tuple[int, str | None]:
    """Validate contributor tier strictly against ``{0, 1, 2}``; fail closed to ``0``."""
    if isinstance(raw_tier, int) and not isinstance(raw_tier, bool):
        if raw_tier in _TIER_LABELS:
            return raw_tier, None
        return 0, f"invalid_contributor_tier_out_of_range:{raw_tier}"
    return 0, f"invalid_contributor_tier_type:{type(raw_tier).__name__}"


def classify_fork_trust(
    verdict: RiskVerdict,
    *,
    contributor_tier: int = 0,
    contributor_reputation: float | None = None,
    is_fork: bool = True,
) -> ForkTrustVerdict:
    """Classify a RiskVerdict with contributor tier/reputation into a ForkTrustVerdict."""
    tier, tier_err = _normalize_contributor_tier(contributor_tier)
    tier_label = _TIER_LABELS[tier]

    reasons: list[str] = [
        f"contributor_tier={tier} ({tier_label})",
        f"is_fork={is_fork}",
    ]
    if tier_err is not None:
        reasons.append(tier_err)
        reasons.append("contributor_tier_fail_closed_to_tier_0")
    if contributor_reputation is not None:
        reasons.append(f"contributor_reputation={contributor_reputation:.2f}")
    reasons.append(f"risk_verdict={verdict.verdict}")
    if verdict.sensitive_paths:
        reasons.append(f"sensitive_paths_touched={len(verdict.sensitive_paths)}")

    if verdict.verdict == VERDICT_BLOCK:
        reasons.append("blocked_by_security_verdict")
        allowed_actions: tuple[str, ...] = ("quarantine", "maintainer_review")
    elif tier == 0:
        if is_fork:
            reasons.append("tier_0_fork_ci_restricted")
        if verdict.sensitive_paths:
            reasons.append("tier_0_sensitive_path_restricted")
        allowed_actions = ("static_scan", "maintainer_review")
    elif tier == 1:
        if verdict.verdict == VERDICT_REVIEW_REQUIRED or verdict.sensitive_paths:
            reasons.append("review_required_before_merge")
            allowed_actions = ("static_scan", "ci_workflow", "maintainer_review")
        else:
            allowed_actions = ("static_scan", "ci_workflow", "auto_triage")
    else:
        if verdict.verdict == VERDICT_REVIEW_REQUIRED or verdict.sensitive_paths:
            reasons.append("review_required_before_merge")
            allowed_actions = ("static_scan", "ci_workflow", "maintainer_review")
        else:
            allowed_actions = ("static_scan", "ci_workflow", "auto_triage", "fast_track_review")

    return ForkTrustVerdict(
        tier=tier,
        tier_label=tier_label,
        risk_verdict=verdict,
        reasons=tuple(reasons),
        allowed_actions=allowed_actions,
    )


def scan_fork_contribution(
    paths: Iterable[str],
    *,
    diff_text: str = "",
    contributor_tier: int = 0,
    contributor_reputation: float | None = None,
    is_fork: bool = True,
    repo_root: Path | None = None,
) -> ForkTrustVerdict:
    """Scan fork contribution paths and diff, returning a ForkTrustVerdict."""
    path_findings, path_sensitive = scan_paths(paths, repo_root=repo_root)
    diff_findings, diff_sensitive = scan_diff(diff_text) if diff_text else ([], [])

    dedup_findings = tuple(dict.fromkeys([*path_findings, *diff_findings]))
    dedup_sensitive = tuple(sorted({*path_sensitive, *diff_sensitive}))

    verdict = evaluate_verdict(dedup_findings, dedup_sensitive)
    return classify_fork_trust(
        verdict,
        contributor_tier=contributor_tier,
        contributor_reputation=contributor_reputation,
        is_fork=is_fork,
    )
