"""SmartScripts Pack (6): Code Quality, Security & Anti-Slop (``quality/*``).

Pure Python 3.10+ stdlib ``$0`` deterministic quality scanners with structured
findings, Markdown reports, and a clean CLI entrypoint.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

CATEGORY = "quality"
COST_TIER = "s0_deterministic"

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        "venv",
        "node_modules",
        "dist",
        "build",
        ".ops",
    }
)

_BINARY_EXTS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bmp",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".7z",
        ".rar",
        ".whl",
        ".pyc",
        ".pyo",
        ".pyd",
        ".so",
        ".dll",
        ".exe",
        ".bin",
        ".mp3",
        ".mp4",
        ".wav",
        ".ogg",
        ".ttf",
        ".woff",
        ".woff2",
        ".sqlite",
        ".db",
    }
)


def _silent_subprocess_kwargs() -> dict[str, Any]:
    """Return Windows-silent subprocess kwargs with a stdlib fallback."""
    try:
        from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

        return windows_silent_subprocess_kwargs()
    except ImportError:
        if sys.platform == "win32":
            return {"creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))}
        return {}


def _resolve_root(repo_root: str | Path | None) -> Path:
    return Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _is_probably_binary(path: Path) -> bool:
    if path.suffix.lower() in _BINARY_EXTS:
        return True
    try:
        with path.open("rb") as fh:
            chunk = fh.read(2048)
        return b"\x00" in chunk
    except OSError:
        return True


def _read_text_safe(path: Path) -> str | None:
    if _is_probably_binary(path):
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _git_tracked_files(root: Path) -> list[Path] | None:
    if not (root / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            check=False,
            timeout=15,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out: list[Path] = []
    for raw in proc.stdout.split(b"\x00"):
        if not raw:
            continue
        rel = raw.decode("utf-8", errors="replace")
        candidate = root / rel
        if candidate.is_file():
            out.append(candidate)
    return out


def _walk_files(
    root: Path,
    *,
    targets: Sequence[str | Path] | None = None,
    suffixes: frozenset[str] | None = None,
    prefer_git: bool = False,
) -> list[Path]:
    if targets:
        collected: list[Path] = []
        seen: set[Path] = set()
        for item in targets:
            p = Path(item)
            if not p.is_absolute():
                p = root / p
            if p.is_file():
                rp = p.resolve()
                if rp not in seen and (suffixes is None or rp.suffix.lower() in suffixes):
                    seen.add(rp)
                    collected.append(rp)
            elif p.is_dir():
                for child in sorted(p.rglob("*")):
                    if not child.is_file():
                        continue
                    if any(part in _SKIP_DIRS for part in child.relative_to(p).parts):
                        continue
                    rp = child.resolve()
                    if rp not in seen and (suffixes is None or rp.suffix.lower() in suffixes):
                        seen.add(rp)
                        collected.append(rp)
        return sorted(collected)

    if prefer_git:
        tracked = _git_tracked_files(root)
        if tracked is not None:
            filtered = [
                p.resolve()
                for p in tracked
                if not any(part in _SKIP_DIRS for part in p.relative_to(root).parts)
                and (suffixes is None or p.suffix.lower() in suffixes)
            ]
            return sorted(set(filtered))

    results: list[Path] = []
    for child in sorted(root.rglob("*")):
        if not child.is_file():
            continue
        try:
            rel_parts = child.relative_to(root).parts
        except ValueError:
            rel_parts = child.parts
        if any(part in _SKIP_DIRS for part in rel_parts):
            continue
        if suffixes is not None and child.suffix.lower() not in suffixes:
            continue
        results.append(child.resolve())
    return results


def _render_markdown(
    *,
    pack_id: str,
    summary: str,
    findings: Sequence[dict[str, Any]],
) -> str:
    lines = [f"# `{pack_id}`", "", summary, ""]
    if not findings:
        lines.append("No findings.")
        return "\n".join(lines)
    lines.extend(
        [
            "| Location | Rule | Severity | Message |",
            "| --- | --- | --- | --- |",
        ]
    )
    for finding in findings:
        loc = f"`{finding.get('file', '')}:{finding.get('line', 1)}`"
        rule = str(finding.get("rule", ""))
        sev = str(finding.get("severity", "medium"))
        msg = str(finding.get("message", "")).replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {loc} | `{rule}` | {sev} | {msg} |")
    return "\n".join(lines)


def _build_result(
    *,
    pack_id: str,
    repo_root: Path,
    summary: str,
    findings: list[dict[str, Any]],
    metrics: dict[str, Any],
    start_ts: float,
    ok: bool | None = None,
) -> dict[str, Any]:
    elapsed_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
    passed = (len(findings) == 0) if ok is None else bool(ok)
    return {
        "ok": passed,
        "pack_id": pack_id,
        "category": CATEGORY,
        "cost_tier": COST_TIER,
        "repo_root": str(repo_root),
        "summary": summary,
        "findings": findings,
        "metrics": metrics,
        "markdown": _render_markdown(pack_id=pack_id, summary=summary, findings=findings),
        "elapsed_ms": elapsed_ms,
    }


# ---------------------------------------------------------------------------
# 1. quality-secret-airlock
# ---------------------------------------------------------------------------

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "api_key_openai_or_openrouter",
        re.compile(r"\b" + "sk" + r"-(?:or-v1-)?[A-Za-z0-9_-]{20,}\b"),
        "Potential OpenAI/OpenRouter API key detected.",
    ),
    (
        "api_key_github",
        re.compile(r"\b" + "ghp" + r"_[A-Za-z0-9]{20,}\b"),
        "Potential GitHub personal access token detected.",
    ),
    (
        "api_key_google",
        re.compile(r"\b" + "AI" + r"za[0-9A-Za-z_-]{20,}\b"),
        "Potential Google API key detected.",
    ),
    (
        "api_key_aws",
        re.compile(r"\b" + "AK" + r"IA[0-9A-Z]{16}\b"),
        "Potential AWS access key ID detected.",
    ),
    (
        "pem_private_key",
        re.compile(r"-----" + "BEGIN " + r"[A-Z0-9 ]*PRIVATE KEY-----"),
        "PEM private key header detected.",
    ),
)

_SECRET_ASSIGN_RE = re.compile(
    r"""(?ix)
    \b([A-Za-z_][A-Za-z0-9_]*(?:api_?key|secret|token|password|passwd|private_?key|auth_?key)[A-Za-z0-9_]*)\b
    \s*[:=]\s*
    ["']([^"'\r\n]{16,})["']
    """
)

_USER_HOME_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "leaked_windows_home_path",
        re.compile(r"[A-Za-z]:\\" + "Users" + r"\\[A-Za-z0-9._-]+(?:\\[^\s\"'`]+)*"),
        "Leaked Windows user-home absolute path detected.",
    ),
    (
        "leaked_macos_home_path",
        re.compile(r"(?<![A-Za-z0-9_])/" + "Users" + r"/[A-Za-z0-9._-]+(?:/[^\s\"'`]+)*"),
        "Leaked macOS user-home absolute path detected.",
    ),
    (
        "leaked_linux_home_path",
        re.compile(r"(?<![A-Za-z0-9_])/" + "home" + r"/[A-Za-z0-9._-]+(?:/[^\s\"'`]+)*"),
        "Leaked Linux user-home absolute path detected.",
    ),
)

_PLACEHOLDER_HINTS: tuple[str, ...] = (
    "example",
    "placeholder",
    "changeme",
    "your_",
    "your-",
    "<your",
    "dummy",
    "fake",
    "xxxx",
    "redacted",
)


def _shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    counts = Counter(value)
    length = len(value)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def run_quality_secret_airlock(
    repo_root: str | Path | None = None,
    *,
    targets: Sequence[str | Path] | None = None,
    entropy_threshold: float = 4.2,
) -> dict[str, Any]:
    """Fail-closed scanner for leaked API keys, high-entropy secrets, and user-home paths."""
    start_ts = time.perf_counter()
    root = _resolve_root(repo_root)
    files = _walk_files(root, targets=targets, prefer_git=True)
    findings: list[dict[str, Any]] = []
    scanned = 0

    for file_path in files:
        text = _read_text_safe(file_path)
        if text is None:
            continue
        scanned += 1
        rel = _rel_posix(file_path, root)
        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            for rule, pattern, msg in _SECRET_PATTERNS:
                if pattern.search(raw_line):
                    findings.append(
                        {
                            "file": rel,
                            "line": line_no,
                            "rule": rule,
                            "severity": "critical",
                            "message": msg,
                        }
                    )

            for match in _SECRET_ASSIGN_RE.finditer(raw_line):
                var_name, literal = match.group(1), match.group(2)
                low = literal.lower()
                if any(hint in low for hint in _PLACEHOLDER_HINTS):
                    continue
                if " " in literal or literal.startswith(("http://", "https://")):
                    continue
                ent = _shannon_entropy(literal)
                if ent >= float(entropy_threshold):
                    findings.append(
                        {
                            "file": rel,
                            "line": line_no,
                            "rule": "high_entropy_secret_assignment",
                            "severity": "high",
                            "message": (
                                f"High-entropy secret assignment for `{var_name}` "
                                f"(entropy={ent:.2f} >= {entropy_threshold:.2f})."
                            ),
                            "variable": var_name,
                            "entropy": round(ent, 3),
                        }
                    )

            for rule, pattern, msg in _USER_HOME_PATTERNS:
                if pattern.search(raw_line):
                    findings.append(
                        {
                            "file": rel,
                            "line": line_no,
                            "rule": rule,
                            "severity": "high",
                            "message": msg,
                        }
                    )

    summary = (
        f"Scanned {scanned} file(s); found {len(findings)} secret/privacy airlock violation(s)."
        if findings
        else f"Scanned {scanned} file(s); secret airlock clean (0 violations)."
    )
    return _build_result(
        pack_id="quality-secret-airlock",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics={"files_scanned": scanned, "findings_count": len(findings)},
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# 2. quality-slop-audit
# ---------------------------------------------------------------------------

_FALLBACK_CONTRAST_RE = re.compile(
    r"(?:"
    r"\b(?:that's|that is|it's|it is)\s+not\b[^.!?\n]{1,80}[,;\u2014-]+\s*(?:that's|that is|it's|it is)\b"
    r"|\bnot\s+(?:(?:just|merely|simply)\s+)?(?:a|an|about)\b[^.!?\n]{1,120}\b(?:it's|it is|that's|that is)\b"
    r"|\b(?:isn't|is not)\s+just\s+(?:a|an|about)\b[^.!?\n]{1,120}"
    r"|\bless\s+about\b[^.!?\n]{1,80}\band\s+more\s+about\b[^.!?\n]{1,80}"
    r")",
    re.IGNORECASE,
)

_FALLBACK_SYCOPHANT_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?(?:Right|Exactly|Spot on|Bingo|Totally|Absolutely|"
    r"Great question|That's a great question|Great point|You nailed it)[.!,\s\u2014-]",
    re.IGNORECASE,
)

_JARGON_TERMS: tuple[str, ...] = (
    "synergy",
    "paradigm",
    "holistic",
    "hyper-scale",
    "hyperscale",
    "leverage",
    "utilize",
    "next-generation",
    "best-in-class",
    "world-class",
    "game-changing",
    "revolutionary",
    "seamless",
    "seamlessly",
    "robust",
    "cutting-edge",
    "delve",
    "tapestry",
    "unlock",
)
_JARGON_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(term) for term in _JARGON_TERMS) + r")\b",
    re.IGNORECASE,
)
_MALFORMED_HEADING_RE = re.compile(r"^(#{1,6})([^#\s])")
_MALFORMED_LINK_RE = re.compile(r"\[[^\]\n]+\]\(\s*\)")


def _default_markdown_files(root: Path) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for name in ("README.md", "CHANGELOG.md", "CONTRIBUTING.md"):
        p = root / name
        if p.is_file():
            rp = p.resolve()
            seen.add(rp)
            found.append(rp)
    for folder in ("docs", "skills", ".claude", ".gemini"):
        d = root / folder
        if d.is_dir():
            for child in sorted(d.rglob("*.md")):
                if any(part in _SKIP_DIRS for part in child.relative_to(root).parts):
                    continue
                rp = child.resolve()
                if rp not in seen:
                    seen.add(rp)
                    found.append(rp)
    if not found:
        return _walk_files(root, suffixes=frozenset({".md"}))
    return sorted(found)


def run_quality_slop_audit(
    repo_root: str | Path | None = None,
    *,
    targets: Sequence[str | Path] | None = None,
    max_jargon_per_line: int = 3,
) -> dict[str, Any]:
    """Audit Markdown docs for AI slop, sycophancy, jargon overload, and broken formatting."""
    start_ts = time.perf_counter()
    root = _resolve_root(repo_root)
    files = (
        _walk_files(root, targets=targets, suffixes=frozenset({".md"}))
        if targets
        else _default_markdown_files(root)
    )

    auditor: Any = None
    try:
        from fractalpus.humanizer.anti_slop_prose_gate import ProseSlopAuditor

        auditor = ProseSlopAuditor(strict_zero=True)
    except ImportError:
        auditor = None

    findings: list[dict[str, Any]] = []
    scanned = 0

    for file_path in files:
        text = _read_text_safe(file_path)
        if text is None:
            continue
        scanned += 1
        rel = _rel_posix(file_path, root)
        lines = text.splitlines()

        if auditor is not None:
            report = auditor.audit(text)
            for item in report.get("findings", ()):
                raw_kind = str(item.get("kind", "prose_slop"))
                norm_rule = (
                    "contrast_crutch"
                    if "contrast" in raw_kind
                    else "sycophant_opener"
                    if "sycophant" in raw_kind
                    else raw_kind
                )
                if norm_rule in {"contrast_crutch", "sycophant_opener"}:
                    findings.append(
                        {
                            "file": rel,
                            "line": int(item.get("line_number", 1)),
                            "rule": norm_rule,
                            "severity": "medium",
                            "message": str(item.get("detail") or f"Detected {norm_rule}."),
                        }
                    )

        in_fence = False
        fence_open_line = 0
        for line_no, raw_line in enumerate(lines, start=1):
            stripped = raw_line.strip()
            if stripped.startswith("```"):
                if not in_fence:
                    in_fence = True
                    fence_open_line = line_no
                else:
                    in_fence = False
                    fence_open_line = 0
                continue
            if in_fence:
                continue

            if _FALLBACK_CONTRAST_RE.search(raw_line) and not any(
                f["file"] == rel and f["line"] == line_no and f["rule"] == "contrast_crutch"
                for f in findings
            ):
                findings.append(
                    {
                        "file": rel,
                        "line": line_no,
                        "rule": "contrast_crutch",
                        "severity": "medium",
                        "message": "AI contrast-crutch phrasing detected.",
                    }
                )
            if _FALLBACK_SYCOPHANT_RE.search(raw_line) and not any(
                f["file"] == rel and f["line"] == line_no and f["rule"] == "sycophant_opener"
                for f in findings
            ):
                findings.append(
                    {
                        "file": rel,
                        "line": line_no,
                        "rule": "sycophant_opener",
                        "severity": "medium",
                        "message": "Sycophantic opener detected.",
                    }
                )

            jargon_hits = _JARGON_RE.findall(raw_line)
            if len(jargon_hits) >= int(max_jargon_per_line):
                findings.append(
                    {
                        "file": rel,
                        "line": line_no,
                        "rule": "jargon_overload",
                        "severity": "low",
                        "message": (
                            f"Jargon overload ({len(jargon_hits)} buzzwords on one line: "
                            f"{', '.join(jargon_hits[:5])})."
                        ),
                    }
                )

            if _MALFORMED_HEADING_RE.match(raw_line):
                findings.append(
                    {
                        "file": rel,
                        "line": line_no,
                        "rule": "malformed_heading",
                        "severity": "low",
                        "message": "Malformed Markdown heading missing space after `#`.",
                    }
                )

            if _MALFORMED_LINK_RE.search(raw_line):
                findings.append(
                    {
                        "file": rel,
                        "line": line_no,
                        "rule": "malformed_link",
                        "severity": "medium",
                        "message": "Malformed Markdown link with empty target `()`.",
                    }
                )

        if in_fence:
            findings.append(
                {
                    "file": rel,
                    "line": fence_open_line or len(lines) or 1,
                    "rule": "unclosed_code_fence",
                    "severity": "high",
                    "message": f"Unclosed fenced code block opened at line {fence_open_line}.",
                }
            )

    summary = (
        f"Audited {scanned} Markdown file(s); found {len(findings)} prose/formatting slop issue(s)."
        if findings
        else f"Audited {scanned} Markdown file(s); anti-slop gate clean (0 issues)."
    )
    return _build_result(
        pack_id="quality-slop-audit",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics={
            "files_scanned": scanned,
            "findings_count": len(findings),
            "used_prose_slop_auditor": auditor is not None,
        },
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# 3. quality-test-theater-scan
# ---------------------------------------------------------------------------

_MOCK_ASSERT_METHODS: frozenset[str] = frozenset(
    {
        "assert_called",
        "assert_called_once",
        "assert_called_with",
        "assert_called_once_with",
        "assert_any_call",
        "assert_has_calls",
        "assert_not_called",
    }
)


def _strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def _is_pass_or_ellipsis_only(stmts: list[ast.stmt]) -> bool:
    if not stmts:
        return True
    for stmt in stmts:
        if isinstance(stmt, ast.Pass):
            continue
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and stmt.value.value is Ellipsis
        ):
            continue
        return False
    return True


def _is_pytest_raises_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in {"raises", "warns", "fail"}:
        return True
    return isinstance(func, ast.Name) and func.id in {"raises", "warns", "fail"}


def _is_unittest_assert_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr.startswith("assert"):
        return func.attr not in _MOCK_ASSERT_METHODS
    return False


def _is_mock_assert_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _MOCK_ASSERT_METHODS
    )


def run_quality_test_theater_scan(
    repo_root: str | Path | None = None,
    *,
    targets: Sequence[str | Path] | None = None,
) -> dict[str, Any]:
    """AST-scan Python tests for hollow asserts, pass-only bodies, and mock tautologies."""
    start_ts = time.perf_counter()
    root = _resolve_root(repo_root)
    if targets:
        files = _walk_files(root, targets=targets, suffixes=frozenset({".py"}))
    else:
        tests_dir = root / "tests"
        files = (
            _walk_files(root, targets=[tests_dir], suffixes=frozenset({".py"}))
            if tests_dir.is_dir()
            else []
        )

    findings: list[dict[str, Any]] = []
    scanned = 0
    test_funcs_scanned = 0

    for file_path in files:
        text = _read_text_safe(file_path)
        if text is None:
            continue
        try:
            tree = ast.parse(text, filename=str(file_path))
        except SyntaxError:
            continue
        scanned += 1
        rel = _rel_posix(file_path, root)

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith("test_"):
                continue
            test_funcs_scanned += 1
            effective_body = _strip_docstring(list(node.body))
            if _is_pass_or_ellipsis_only(effective_body):
                findings.append(
                    {
                        "file": rel,
                        "line": node.lineno,
                        "rule": "hollow_test_body",
                        "severity": "high",
                        "function": node.name,
                        "message": f"Test `{node.name}` has a pass/ellipsis-only body.",
                    }
                )
                continue

            real_asserts = 0
            mock_asserts = 0
            constant_truthy_lines: list[int] = []

            for sub in ast.walk(node):
                if isinstance(sub, ast.Assert):
                    if isinstance(sub.test, ast.Constant) and bool(sub.test.value) is True:
                        constant_truthy_lines.append(sub.lineno)
                    else:
                        real_asserts += 1
                elif _is_pytest_raises_call(sub) or _is_unittest_assert_call(sub):
                    real_asserts += 1
                elif _is_mock_assert_call(sub):
                    mock_asserts += 1

            for ln in constant_truthy_lines:
                findings.append(
                    {
                        "file": rel,
                        "line": ln,
                        "rule": "constant_truthy_assert",
                        "severity": "high",
                        "function": node.name,
                        "message": f"Test `{node.name}` uses a constant truthy `assert`.",
                    }
                )

            if real_asserts == 0 and mock_asserts > 0:
                findings.append(
                    {
                        "file": rel,
                        "line": node.lineno,
                        "rule": "mock_only_assertions",
                        "severity": "medium",
                        "function": node.name,
                        "message": (
                            f"Test `{node.name}` only checks mock calls without verifying "
                            "return values or state."
                        ),
                    }
                )
            elif real_asserts == 0 and mock_asserts == 0 and not constant_truthy_lines:
                findings.append(
                    {
                        "file": rel,
                        "line": node.lineno,
                        "rule": "zero_assertions",
                        "severity": "high",
                        "function": node.name,
                        "message": f"Test `{node.name}` contains zero assertions.",
                    }
                )

    summary = (
        f"Scanned {scanned} test file(s) ({test_funcs_scanned} test functions); "
        f"found {len(findings)} test-theater finding(s)."
        if findings
        else f"Scanned {scanned} test file(s) ({test_funcs_scanned} test functions); "
        "0 test-theater findings."
    )
    return _build_result(
        pack_id="quality-test-theater-scan",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics={
            "files_scanned": scanned,
            "test_functions_scanned": test_funcs_scanned,
            "findings_count": len(findings),
        },
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# 4. quality-windows-headless-check
# ---------------------------------------------------------------------------

_SUBPROCESS_CALL_NAMES: frozenset[str] = frozenset(
    {"run", "Popen", "check_output", "call", "check_call"}
)
_HEADLESS_HELPER_NAMES: frozenset[str] = frozenset(
    {
        "windows_silent_subprocess_kwargs",
        "headless_subprocess_kwargs",
        "_silent_subprocess_kwargs",
        "_windows_silent_subprocess_kwargs",
        "_headless_subprocess_kwargs",
    }
)


def _call_name_for_subprocess(call: ast.Call, imported_direct: set[str]) -> str | None:
    func = call.func
    if (
        isinstance(func, ast.Attribute)
        and func.attr in _SUBPROCESS_CALL_NAMES
        and isinstance(func.value, ast.Name)
        and func.value.id == "subprocess"
    ):
        return f"subprocess.{func.attr}"
    if isinstance(func, ast.Name) and func.id in imported_direct:
        return f"subprocess.{func.id}"
    return None


def _expr_references_headless(node: ast.AST, safe_vars: set[str]) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and (
            sub.id in _HEADLESS_HELPER_NAMES
            or sub.id in safe_vars
            or "CREATE_NO_WINDOW" in sub.id
        ):
            return True
        if isinstance(sub, ast.Attribute) and (
            sub.attr in _HEADLESS_HELPER_NAMES or "CREATE_NO_WINDOW" in sub.attr
        ):
            return True
    return False


def run_quality_windows_headless_check(
    repo_root: str | Path | None = None,
    *,
    targets: Sequence[str | Path] | None = None,
) -> dict[str, Any]:
    """AST-scan Python files for subprocess calls missing Windows headless kwargs/flags."""
    start_ts = time.perf_counter()
    root = _resolve_root(repo_root)
    files = _walk_files(root, targets=targets, suffixes=frozenset({".py"}))
    findings: list[dict[str, Any]] = []
    scanned = 0
    calls_checked = 0

    for file_path in files:
        text = _read_text_safe(file_path)
        if text is None:
            continue
        try:
            tree = ast.parse(text, filename=str(file_path))
        except SyntaxError:
            continue
        scanned += 1
        rel = _rel_posix(file_path, root)

        imported_direct: set[str] = set()
        safe_vars: set[str] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
                for alias in node.names:
                    if alias.name in _SUBPROCESS_CALL_NAMES:
                        imported_direct.add(alias.asname or alias.name)
            elif isinstance(node, ast.Assign):
                if _expr_references_headless(node.value, safe_vars):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            safe_vars.add(tgt.id)
            elif (
                isinstance(node, ast.AnnAssign)
                and node.value is not None
                and _expr_references_headless(node.value, safe_vars)
                and isinstance(node.target, ast.Name)
            ):
                safe_vars.add(node.target.id)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            call_label = _call_name_for_subprocess(node, imported_direct)
            if call_label is None:
                continue
            calls_checked += 1

            has_headless = False
            for kw in node.keywords:
                if kw.arg == "creationflags":
                    has_headless = True
                    break
                if kw.arg is None and _expr_references_headless(kw.value, safe_vars):
                    has_headless = True
                    break

            if not has_headless:
                findings.append(
                    {
                        "file": rel,
                        "line": node.lineno,
                        "rule": "missing_windows_headless_flags",
                        "severity": "high",
                        "call": call_label,
                        "message": (
                            f"`{call_label}` omits `creationflags` / "
                            "`windows_silent_subprocess_kwargs()`."
                        ),
                    }
                )

    summary = (
        f"Scanned {scanned} Python file(s) ({calls_checked} subprocess call(s)); "
        f"found {len(findings)} headless-compliance violation(s)."
        if findings
        else f"Scanned {scanned} Python file(s) ({calls_checked} subprocess call(s)); "
        "all subprocess calls are Windows-headless compliant."
    )
    return _build_result(
        pack_id="quality-windows-headless-check",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics={
            "files_scanned": scanned,
            "subprocess_calls_checked": calls_checked,
            "findings_count": len(findings),
        },
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# 5. quality-doc-link-verify
# ---------------------------------------------------------------------------

_MD_LINK_RE = re.compile(r"!?\[[^\]\n]*\]\(([^)\n]+)\)")
_HTML_ATTR_RE = re.compile(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_EXTERNAL_PREFIXES: tuple[str, ...] = ("http://", "https://", "mailto:", "tel:", "data:", "javascript:")


def _clean_link_target(raw_target: str) -> str:
    target = raw_target.strip()
    if target.startswith("<") and ">" in target:
        target = target[1 : target.index(">")].strip()
    else:
        # Strip optional Markdown link title: path/to/file.md "Title"
        target = target.split()[0] if target else ""
    target = target.split("#", 1)[0].split("?", 1)[0].strip()
    return unquote(target)


def run_quality_doc_link_verify(
    repo_root: str | Path | None = None,
    *,
    targets: Sequence[str | Path] | None = None,
) -> dict[str, Any]:
    """Verify local relative Markdown links and HTML src/href paths exist on disk."""
    start_ts = time.perf_counter()
    root = _resolve_root(repo_root)
    if targets:
        files = _walk_files(root, targets=targets, suffixes=frozenset({".md"}))
    else:
        files = []
        readme = root / "README.md"
        if readme.is_file():
            files.append(readme.resolve())
        docs_dir = root / "docs"
        if docs_dir.is_dir():
            files.extend(_walk_files(root, targets=[docs_dir], suffixes=frozenset({".md"})))
        files = sorted(set(files))

    findings: list[dict[str, Any]] = []
    scanned = 0
    links_checked = 0

    for file_path in files:
        text = _read_text_safe(file_path)
        if text is None:
            continue
        scanned += 1
        rel = _rel_posix(file_path, root)
        in_fence = False

        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            if raw_line.strip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue

            raw_targets: list[str] = []
            for m in _MD_LINK_RE.finditer(raw_line):
                raw_targets.append(m.group(1))
            for m in _HTML_ATTR_RE.finditer(raw_line):
                raw_targets.append(m.group(1))

            for raw_t in raw_targets:
                stripped = raw_t.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.lower().startswith(_EXTERNAL_PREFIXES):
                    continue
                cleaned = _clean_link_target(stripped)
                if not cleaned:
                    continue
                links_checked += 1

                if cleaned.startswith("/"):
                    candidate = root / cleaned.lstrip("/")
                else:
                    candidate = (file_path.parent / cleaned).resolve()

                if not candidate.exists():
                    findings.append(
                        {
                            "file": rel,
                            "line": line_no,
                            "rule": "broken_local_link",
                            "severity": "high",
                            "target": cleaned,
                            "message": f"Broken local doc link target `{cleaned}` does not exist.",
                        }
                    )

    summary = (
        f"Verified {links_checked} local link(s) across {scanned} doc file(s); "
        f"found {len(findings)} broken link(s)."
        if findings
        else f"Verified {links_checked} local link(s) across {scanned} doc file(s); "
        "all local links exist."
    )
    return _build_result(
        pack_id="quality-doc-link-verify",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics={
            "files_scanned": scanned,
            "links_checked": links_checked,
            "findings_count": len(findings),
        },
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# 6. quality-godfile-radar
# ---------------------------------------------------------------------------


def _symbol_cluster_key(name: str) -> str:
    clean = name.lstrip("_")
    if not clean:
        return "core"
    if "_" in clean:
        return clean.split("_", 1)[0].lower()
    # CamelCase class name: take leading word
    m = re.match(r"([A-Z][a-z0-9]+)", clean)
    if m:
        return m.group(1).lower()
    return clean.lower()


def _propose_strangler_splits(stem: str, tree: ast.Module) -> list[dict[str, Any]]:
    clusters: dict[str, list[str]] = defaultdict(list)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            clusters[_symbol_cluster_key(node.name)].append(node.name)

    ranked = sorted(clusters.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    splits: list[dict[str, Any]] = []
    for key, symbols in ranked[:6]:
        splits.append(
            {
                "proposed_module": f"{stem}_{key}.py",
                "cluster": key,
                "symbol_count": len(symbols),
                "symbols": symbols[:12],
            }
        )
    return splits


def run_quality_godfile_radar(
    repo_root: str | Path | None = None,
    *,
    targets: Sequence[str | Path] | None = None,
    threshold_loc: int = 600,
    top_n: int = 15,
) -> dict[str, Any]:
    """Rank oversized Python god-files and propose Strangler-Fig cellular split plans."""
    start_ts = time.perf_counter()
    root = _resolve_root(repo_root)
    files = _walk_files(root, targets=targets, suffixes=frozenset({".py"}))

    candidates: list[dict[str, Any]] = []
    scanned = 0

    for file_path in files:
        text = _read_text_safe(file_path)
        if text is None:
            continue
        scanned += 1
        loc = len(text.splitlines())
        if loc < int(threshold_loc):
            continue
        try:
            tree = ast.parse(text, filename=str(file_path))
        except SyntaxError:
            continue
        top_symbols = [
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ]
        rel = _rel_posix(file_path, root)
        splits = _propose_strangler_splits(file_path.stem, tree)
        candidates.append(
            {
                "file": rel,
                "line": 1,
                "rule": "oversized_godfile",
                "severity": "high" if loc >= int(threshold_loc) * 2 else "medium",
                "loc": loc,
                "top_level_symbols": len(top_symbols),
                "proposed_splits": splits,
                "message": (
                    f"`{rel}` has {loc} LOC and {len(top_symbols)} top-level symbols "
                    f"(threshold={threshold_loc}); proposed {len(splits)} cellular split(s)."
                ),
            }
        )

    candidates.sort(key=lambda item: (-int(item["loc"]), -int(item["top_level_symbols"]), item["file"]))
    findings = candidates[: max(1, int(top_n))]

    summary = (
        f"Scanned {scanned} Python file(s); found {len(candidates)} god-file(s) >= {threshold_loc} LOC "
        f"(reporting top {len(findings)})."
        if findings
        else f"Scanned {scanned} Python file(s); 0 god-files >= {threshold_loc} LOC."
    )
    return _build_result(
        pack_id="quality-godfile-radar",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics={
            "files_scanned": scanned,
            "godfiles_total": len(candidates),
            "findings_count": len(findings),
            "threshold_loc": int(threshold_loc),
        },
        start_ts=start_ts,
    )


# ---------------------------------------------------------------------------
# Registry & CLI
# ---------------------------------------------------------------------------

PACK_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "quality-secret-airlock": run_quality_secret_airlock,
    "quality-slop-audit": run_quality_slop_audit,
    "quality-test-theater-scan": run_quality_test_theater_scan,
    "quality-windows-headless-check": run_quality_windows_headless_check,
    "quality-doc-link-verify": run_quality_doc_link_verify,
    "quality-godfile-radar": run_quality_godfile_radar,
}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="quality_packs",
        description="SmartScripts Pack (6): Code Quality, Security & Anti-Slop (quality/*).",
    )
    parser.add_argument("--list", action="store_true", help="List available quality packs.")
    parser.add_argument("--pack", choices=sorted(PACK_HANDLERS), help="Pack ID to execute.")
    parser.add_argument("--repo-root", default=None, help="Target repository root directory.")
    parser.add_argument(
        "--threshold-loc",
        type=int,
        default=600,
        help="LOC threshold for quality-godfile-radar (default: 600).",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    parser.add_argument("--markdown", action="store_true", help="Emit Markdown output.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.list or not args.pack:
        payload = {"category": CATEGORY, "packs": sorted(PACK_HANDLERS)}
        if args.as_json:
            print(json.dumps(payload, indent=2))
        else:
            for pack_id in payload["packs"]:
                print(pack_id)
        return 0

    handler = PACK_HANDLERS[args.pack]
    if args.pack == "quality-godfile-radar":
        result = handler(args.repo_root, threshold_loc=args.threshold_loc)
    else:
        result = handler(args.repo_root)

    if args.markdown:
        print(result["markdown"])
    else:
        print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


__all__ = [
    "CATEGORY",
    "COST_TIER",
    "PACK_HANDLERS",
    "main",
    "run_quality_doc_link_verify",
    "run_quality_godfile_radar",
    "run_quality_secret_airlock",
    "run_quality_slop_audit",
    "run_quality_test_theater_scan",
    "run_quality_windows_headless_check",
]

if __name__ == "__main__":
    raise SystemExit(main())
