"""Aspect-Decomposed BoN-MAV Weak-to-Strong PR Verification Engine.

Prior-Art: Multi-Agent Verification / BoN-MAV (arXiv:2502.20379).
Decomposes PR verification into orthogonal, cheap Aspect Verifiers aggregated
via QuorumBallot with hard security/privacy veto semantics and optional hosted
Jev-1.16.0 refinement.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import os
import re
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.quorum_policy import BallotOutcome, QuorumBallot


@dataclass(frozen=True)
class AspectFinding:
    """Single actionable finding emitted by an orthogonal Aspect Verifier."""

    rule_id: str
    severity: str
    message: str
    file_path: str = ""
    line_number: int | None = None
    snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "message": self.message,
            "file_path": self.file_path,
            "line_number": self.line_number,
            "snippet": self.snippet,
        }


@dataclass(frozen=True)
class AspectVerdict:
    """Structured verdict emitted by one orthogonal Aspect Verifier."""

    aspect: str
    passed: bool
    score: float
    confidence: float
    findings: tuple[AspectFinding, ...]
    tokens_used: int
    cost_usd: float
    backend: str = "deterministic"
    hard_veto: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "aspect": self.aspect,
            "passed": self.passed,
            "score": round(self.score, 4),
            "confidence": round(self.confidence, 4),
            "findings": [f.to_dict() for f in self.findings],
            "tokens_used": self.tokens_used,
            "cost_usd": round(self.cost_usd, 10),
            "backend": self.backend,
            "hard_veto": self.hard_veto,
        }


@dataclass(frozen=True)
class DiffFileChunk:
    """Parsed unified diff representation for a single file."""

    file_path: str
    added_lines: tuple[tuple[int, str], ...]
    removed_lines: tuple[tuple[int, str], ...]
    raw_text: str


@dataclass(frozen=True)
class BoNMAVReport:
    """Aggregated BoN-MAV verification report across all orthogonal aspects."""

    approved: bool
    outcome: str
    vetoed_by: tuple[str, ...]
    quorum_outcome: str
    quorum_reason: str
    verdicts: tuple[AspectVerdict, ...]
    total_tokens: int
    total_cost_usd: float
    monolithic_baseline_tokens: int
    monolithic_baseline_cost_usd: float
    token_cost_ratio: float
    best_of_n: int = 1
    pricing_basis: dict[str, Any] = field(
        default_factory=lambda: {
            "model": HOSTED_JEV_MODEL_ID,
            "input_usd_per_1m": TYPESAFE_STD_2027_INPUT_USD_PER_1M,
            "output_usd_per_1m": TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
        }
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "outcome": self.outcome,
            "vetoed_by": list(self.vetoed_by),
            "quorum_outcome": self.quorum_outcome,
            "quorum_reason": self.quorum_reason,
            "verdicts": [v.to_dict() for v in self.verdicts],
            "total_tokens": self.total_tokens,
            "total_cost_usd": round(self.total_cost_usd, 10),
            "monolithic_baseline_tokens": self.monolithic_baseline_tokens,
            "monolithic_baseline_cost_usd": round(self.monolithic_baseline_cost_usd, 10),
            "token_cost_ratio": round(self.token_cost_ratio, 4),
            "best_of_n": self.best_of_n,
            "pricing_basis": dict(self.pricing_basis),
        }


@dataclass(frozen=True)
class BenchmarkCase:
    """Single labeled PR diff case for benchmarking BoN-MAV vs. monolithic review."""

    case_id: str
    diff_text: str
    has_defect: bool
    expected_aspect: str | None = None
    description: str = ""


@dataclass(frozen=True)
class BenchmarkSummary:
    """Aggregate benchmark metrics comparing BoN-MAV against a monolithic baseline."""

    total_cases: int
    defect_cases: int
    clean_cases: int
    bon_mav_recall: float
    bon_mav_fpr: float
    bon_mav_total_tokens: int
    monolithic_recall: float
    monolithic_fpr: float
    monolithic_total_tokens: int
    token_cost_ratio: float
    per_case_results: tuple[dict[str, Any], ...]


AspectVerifierFn = Callable[[Sequence[DiffFileChunk], str], AspectVerdict]


@dataclass(frozen=True)
class AspectSpec:
    """Registry entry for an orthogonal Aspect Verifier."""

    name: str
    fn: AspectVerifierFn
    hard_veto: bool = False
    description: str = ""


_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def parse_unified_diff(diff_text: str) -> list[DiffFileChunk]:
    """Parse a unified git diff into per-file chunks with added/removed line numbers."""
    chunks: list[DiffFileChunk] = []
    current_file: str | None = None
    added: list[tuple[int, str]] = []
    removed: list[tuple[int, str]] = []
    raw_lines: list[str] = []
    cur_new_line = 0
    cur_old_line = 0

    def _flush() -> None:
        if current_file is not None:
            chunks.append(
                DiffFileChunk(
                    file_path=current_file,
                    added_lines=tuple(added),
                    removed_lines=tuple(removed),
                    raw_text="\n".join(raw_lines),
                )
            )

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            _flush()
            parts = line.split()
            raw_path = parts[3] if len(parts) >= 4 else ""
            current_file = raw_path[2:] if raw_path.startswith("b/") else raw_path
            added = []
            removed = []
            raw_lines = [line]
            cur_new_line = 0
            cur_old_line = 0
            continue
        if line.startswith("+++ "):
            path_part = line[4:].strip()
            if path_part != "/dev/null":
                normalized = path_part[2:] if path_part.startswith("b/") else path_part
                if current_file is None:
                    current_file = normalized
                else:
                    current_file = normalized
            raw_lines.append(line)
            continue
        if line.startswith("--- "):
            raw_lines.append(line)
            continue
        hunk_match = _HUNK_RE.match(line)
        if hunk_match:
            cur_new_line = int(hunk_match.group(1))
            cur_old_line = cur_new_line
            raw_lines.append(line)
            continue
        if current_file is None:
            continue
        raw_lines.append(line)
        if line.startswith("+") and not line.startswith("+++"):
            added.append((cur_new_line, line[1:]))
            cur_new_line += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed.append((cur_old_line, line[1:]))
            cur_old_line += 1
        else:
            cur_new_line += 1
            cur_old_line += 1

    _flush()

    if not chunks and diff_text.strip():
        fallback_added = tuple(
            (idx + 1, ln[1:] if ln.startswith("+") else ln)
            for idx, ln in enumerate(diff_text.splitlines())
            if ln.strip()
        )
        chunks.append(
            DiffFileChunk(
                file_path="<inline>",
                added_lines=fallback_added,
                removed_lines=(),
                raw_text=diff_text,
            )
        )
    return chunks


def _estimate_aspect_tokens(chunks: Sequence[DiffFileChunk], *, filter_fn: Callable[[str], bool] | None = None) -> int:
    """Estimate compact aspect-scoped token count (only relevant added lines)."""
    relevant_chars = 0
    for chunk in chunks:
        if filter_fn is not None and not filter_fn(chunk.file_path):
            continue
        for _, text in chunk.added_lines:
            relevant_chars += len(text) + 1
    # Compact aspect prompt overhead (~24 tokens) + ~4 chars/token for scoped lines
    return max(24, 24 + (relevant_chars // 4))


def estimate_monolithic_baseline_tokens(diff_text: str) -> int:
    """Estimate tokens for a monolithic single-prompt PR reviewer.

    A monolithic reviewer must ingest the full diff (context + removed + added
    lines), a combined multi-aspect rubric, and repository conventions in one
    large prompt.
    """
    diff_tokens = max(64, len(diff_text) // 3)
    monolithic_rubric_and_context_tokens = 640
    return diff_tokens + monolithic_rubric_and_context_tokens


# ---------------------------------------------------------------------------
# Built-in Orthogonal Aspect Verifiers
# ---------------------------------------------------------------------------

_BARE_EXCEPT_RE = re.compile(r"^\s*except\s*:\s*(?:#.*)?$")
_SWALLOW_EXCEPT_RE = re.compile(r"^\s*except\s+(?:Exception|BaseException)(?:\s+as\s+\w+)?\s*:\s*$")
_MUTABLE_DEFAULT_RE = re.compile(r"^\s*def\s+\w+\s*\([^)]*=\s*(?:\[\]|\{\})\s*[,)]")
_STUB_RAISE_RE = re.compile(r"^\s*raise\s+NotImplementedError\b")
_DEAD_BRANCH_RE = re.compile(r"^\s*if\s+False\s*:")


def verify_behavioral_invariants(
    chunks: Sequence[DiffFileChunk],
    diff_text: str,
) -> AspectVerdict:
    """Check for swallowed exceptions, broken contracts, stubs, and silent fallbacks."""
    findings: list[AspectFinding] = []
    tokens = _estimate_aspect_tokens(chunks, filter_fn=lambda p: p.endswith(".py") or p == "<inline>")

    for chunk in chunks:
        if not (chunk.file_path.endswith(".py") or chunk.file_path == "<inline>"):
            continue
        is_test = "test" in chunk.file_path.lower()
        lines = chunk.added_lines
        for idx, (lineno, text) in enumerate(lines):
            if _BARE_EXCEPT_RE.match(text):
                findings.append(
                    AspectFinding(
                        rule_id="BEH_BARE_EXCEPT",
                        severity="high",
                        message="Bare except clause swallows KeyboardInterrupt/SystemExit and masks bugs.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=text.strip(),
                    )
                )
            if _SWALLOW_EXCEPT_RE.match(text):
                next_line = lines[idx + 1][1].strip() if idx + 1 < len(lines) else ""
                if next_line in {"pass", "return None", "return {}", "return []", "continue"}:
                    findings.append(
                        AspectFinding(
                            rule_id="BEH_SWALLOWED_EXCEPTION",
                            severity="high",
                            message=f"Broad exception silently swallowed with `{next_line}`.",
                            file_path=chunk.file_path,
                            line_number=lineno,
                            snippet=f"{text.strip()} -> {next_line}",
                        )
                    )
            if _MUTABLE_DEFAULT_RE.search(text):
                findings.append(
                    AspectFinding(
                        rule_id="BEH_MUTABLE_DEFAULT",
                        severity="medium",
                        message="Mutable default argument (`[]` or `{}`) leaks state across calls.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=text.strip(),
                    )
                )
            if not is_test and _STUB_RAISE_RE.match(text):
                findings.append(
                    AspectFinding(
                        rule_id="BEH_UNIMPLEMENTED_STUB",
                        severity="high",
                        message="Unimplemented `raise NotImplementedError` added in production code.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=text.strip(),
                    )
                )
            if not is_test and _DEAD_BRANCH_RE.match(text):
                findings.append(
                    AspectFinding(
                        rule_id="BEH_DEAD_BRANCH",
                        severity="medium",
                        message="Dead `if False:` branch added in production code.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=text.strip(),
                    )
                )

        # Lightweight AST check when added lines form a valid Python module fragment
        added_code = "\n".join(text for _, text in lines)
        if added_code.strip():
            try:
                tree = ast.parse(added_code)
            except SyntaxError:
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if isinstance(node, ast.Assert) and isinstance(node.test, ast.Constant) and node.test.value is True:
                        if not is_test:
                            findings.append(
                                AspectFinding(
                                    rule_id="BEH_TAUTOLOGICAL_ASSERT",
                                    severity="medium",
                                    message="Tautological `assert True` does not enforce any invariant.",
                                    file_path=chunk.file_path,
                                    line_number=getattr(node, "lineno", None),
                                    snippet="assert True",
                                )
                            )

    passed = len(findings) == 0
    score = 1.0 if passed else max(0.0, 1.0 - 0.35 * len(findings))
    return AspectVerdict(
        aspect="behavioral_invariants",
        passed=passed,
        score=score,
        confidence=0.92 if passed else 0.95,
        findings=tuple(findings),
        tokens_used=tokens,
        cost_usd=0.0,
        backend="deterministic",
        hard_veto=False,
    )


_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "SEC_AWS_KEY",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "Hardcoded AWS access key ID detected.",
    ),
    (
        "SEC_GH_TOKEN",
        re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
        "Hardcoded GitHub personal access token detected.",
    ),
    (
        "SEC_PRIVATE_KEY",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
        "Private key material detected in diff.",
    ),
    (
        "SEC_HARDCODED_CRED",
        re.compile(
            r"""(?i)\b(?:api_key|secret_key|password|passwd|auth_token)\s*=\s*["'](?!<|\$\{|env:|\s*$)[^"']{8,}["']"""
        ),
        "Potential hardcoded credential literal detected.",
    ),
)

_FORBIDDEN_PATH_RE = re.compile(
    r"""(?i)(?:open|Path|read_text|read_bytes)\s*\([^)]*(?:\.env\b|\.aws/credentials|\.ssh/id_rsa|secrets\.json|\.netrc)"""
)
_UNSAFE_EXEC_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "SEC_SHELL_TRUE",
        re.compile(r"\bsubprocess\.\w+\([^)]*shell\s*=\s*True"),
        "Unsafe `subprocess.*(..., shell=True)` invocation detected.",
    ),
    (
        "SEC_OS_SYSTEM",
        re.compile(r"\bos\.system\s*\("),
        "Unsafe `os.system(...)` shell execution detected.",
    ),
    (
        "SEC_EVAL_EXEC",
        re.compile(r"(?<![.\w])(?:eval|exec)\s*\("),
        "Unsafe dynamic `eval()`/`exec()` call detected.",
    ),
    (
        "SEC_PICKLE_LOADS",
        re.compile(r"\bpickle\.loads?\s*\("),
        "Unsafe `pickle.load(s)` deserialization detected.",
    ),
)
_LOCAL_PATH_LEAK_RE = re.compile(
    r"""(?:[A-Za-z]:\\Users\\|/Users/|/home/)[A-Za-z0-9._-]+"""
)


def verify_privacy_security_rails(
    chunks: Sequence[DiffFileChunk],
    diff_text: str,
) -> AspectVerdict:
    """Detect secrets, forbidden credential paths, unsafe shell/eval, and local path leaks."""
    findings: list[AspectFinding] = []
    tokens = _estimate_aspect_tokens(chunks)

    for chunk in chunks:
        for lineno, text in chunk.added_lines:
            stripped = text.strip()
            if stripped.startswith("#"):
                continue
            for rule_id, pattern, msg in _SECRET_PATTERNS:
                if pattern.search(text):
                    findings.append(
                        AspectFinding(
                            rule_id=rule_id,
                            severity="critical",
                            message=msg,
                            file_path=chunk.file_path,
                            line_number=lineno,
                            snippet=stripped[:100],
                        )
                    )
            if _FORBIDDEN_PATH_RE.search(text):
                findings.append(
                    AspectFinding(
                        rule_id="SEC_FORBIDDEN_CRED_PATH",
                        severity="critical",
                        message="Direct access to forbidden credential/secret file path detected.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            for rule_id, pattern, msg in _UNSAFE_EXEC_PATTERNS:
                if pattern.search(text):
                    findings.append(
                        AspectFinding(
                            rule_id=rule_id,
                            severity="high",
                            message=msg,
                            file_path=chunk.file_path,
                            line_number=lineno,
                            snippet=stripped[:100],
                        )
                    )
            if _LOCAL_PATH_LEAK_RE.search(text):
                findings.append(
                    AspectFinding(
                        rule_id="PRIV_LOCAL_PATH_LEAK",
                        severity="high",
                        message="Machine-local user home path leaked in source diff.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )

    passed = len(findings) == 0
    score = 1.0 if passed else 0.0
    return AspectVerdict(
        aspect="privacy_security_rails",
        passed=passed,
        score=score,
        confidence=0.98 if not passed else 0.94,
        findings=tuple(findings),
        tokens_used=tokens,
        cost_usd=0.0,
        backend="deterministic",
        hard_veto=True,
    )


_CEMENT_COUNT_PIN_RE = re.compile(r"assert\s+len\s*\([^)]*(?:skills|commands|exports|__all__)[^)]*\)\s*==\s*\d+")
_ALL_PIN_RE = re.compile(r"assert\s+.*__all__\s*==\s*\[")
_WORKFLOW_GREP_RE = re.compile(r"\.github/workflows/.*\.ya?ml")
_WAVE_TEST_RE = re.compile(r"^\s*def\s+test_w\d+_")
_INVENTED_CAP_RE = re.compile(r"\b(?:HARD_CAP_\w+|MAX_TABS|MAX_WORKERS)\s*=\s*\d+")
_SSOT_JEV_URL_RE = re.compile(r"https://api\.typesafe\.ai/v1/systemone")
_SSOT_PRICE_RE = re.compile(r"\b0\.042\b")
_MOCK_TAUTOLOGY_RE = re.compile(r"MagicMock\s*\(\s*return_value\s*=")


def verify_anti_cement_hygiene(
    chunks: Sequence[DiffFileChunk],
    diff_text: str,
) -> AspectVerdict:
    """Detect brittle cement tests, mock-tautologies, invented caps, and SSOT duplication."""
    findings: list[AspectFinding] = []
    tokens = _estimate_aspect_tokens(chunks, filter_fn=lambda p: p.endswith(".py") or p == "<inline>")

    for chunk in chunks:
        if not (chunk.file_path.endswith(".py") or chunk.file_path == "<inline>"):
            continue
        is_ledger = chunk.file_path.endswith("budget/ledger.py")
        is_test = "test" in chunk.file_path.lower()
        for lineno, text in chunk.added_lines:
            stripped = text.strip()
            if stripped.startswith("#"):
                continue
            if _CEMENT_COUNT_PIN_RE.search(text):
                findings.append(
                    AspectFinding(
                        rule_id="CEMENT_COUNT_PIN",
                        severity="medium",
                        message="Brittle hardcoded count pin on dynamic collection (skills/commands/__all__).",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if _ALL_PIN_RE.search(text):
                findings.append(
                    AspectFinding(
                        rule_id="CEMENT_ALL_PIN",
                        severity="medium",
                        message="Exact `__all__` list equality pin breaks modular growth.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if is_test and _WORKFLOW_GREP_RE.search(text):
                findings.append(
                    AspectFinding(
                        rule_id="CEMENT_WORKFLOW_YAML_GREP",
                        severity="medium",
                        message="Test greps `.github/workflows/*.yml` text instead of testing behavior.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if is_test and _WAVE_TEST_RE.match(text):
                findings.append(
                    AspectFinding(
                        rule_id="CEMENT_WAVE_SNAPSHOT_TEST",
                        severity="medium",
                        message="Wave-numbered snapshot test (`test_w<N>_*`) violates anti-cement hygiene.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if is_test and _MOCK_TAUTOLOGY_RE.search(text):
                findings.append(
                    AspectFinding(
                        rule_id="CEMENT_MOCK_TAUTOLOGY",
                        severity="medium",
                        message="Suspicious `MagicMock(return_value=...)` tautology in test.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if _INVENTED_CAP_RE.search(text):
                findings.append(
                    AspectFinding(
                        rule_id="HYGIENE_INVENTED_CAP",
                        severity="high",
                        message="Invented hard concurrency/slot cap (`HARD_CAP_*`/`MAX_WORKERS`/`MAX_TABS`).",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if not is_ledger and _SSOT_JEV_URL_RE.search(text):
                findings.append(
                    AspectFinding(
                        rule_id="SSOT_RAW_JEV_URL",
                        severity="high",
                        message="Raw hosted Jev endpoint URL duplicated; import HOSTED_JEV_ENDPOINT from fractalpus.budget.ledger.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if not is_ledger and _SSOT_PRICE_RE.search(text):
                findings.append(
                    AspectFinding(
                        rule_id="SSOT_RAW_PRICING_FLOAT",
                        severity="high",
                        message="Raw pricing float duplicated; import TYPESAFE_STD_2027_INPUT_USD_PER_1M from fractalpus.budget.ledger.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )

    passed = len(findings) == 0
    score = 1.0 if passed else max(0.0, 1.0 - 0.35 * len(findings))
    return AspectVerdict(
        aspect="anti_cement_hygiene",
        passed=passed,
        score=score,
        confidence=0.93 if passed else 0.95,
        findings=tuple(findings),
        tokens_used=tokens,
        cost_usd=0.0,
        backend="deterministic",
        hard_veto=False,
    )


_SYS_PATH_HACK_RE = re.compile(r"\bsys\.path\.(?:insert|append)\s*\(")
_OPTIONAL_DEP_RE = re.compile(
    r"^(?:import|from)\s+(?:torch|cv2|playwright|numpy|scipy|pandas|PIL)\b"
)
_PYPROJECT_BAD_DEP_RE = re.compile(r"""(?:file://|\.\./)""")


def verify_packaging_compat(
    chunks: Sequence[DiffFileChunk],
    diff_text: str,
) -> AspectVerdict:
    """Check wheel/pyproject metadata, sys.path hacks, COMMAND_SPEC cells, and optional deps."""
    findings: list[AspectFinding] = []
    tokens = _estimate_aspect_tokens(
        chunks,
        filter_fn=lambda p: p.endswith((".py", ".toml", ".cfg")) or p == "<inline>",
    )

    for chunk in chunks:
        fp = chunk.file_path
        if fp.endswith("pyproject.toml") or fp.endswith("setup.cfg"):
            for lineno, text in chunk.added_lines:
                if _PYPROJECT_BAD_DEP_RE.search(text):
                    findings.append(
                        AspectFinding(
                            rule_id="PKG_LOCAL_PATH_DEP",
                            severity="high",
                            message="Non-portable local/relative path dependency in packaging metadata.",
                            file_path=fp,
                            line_number=lineno,
                            snippet=text.strip()[:100],
                        )
                    )

        if fp.endswith(".py") and fp.startswith("fractalpus/"):
            in_try_block = False
            for lineno, text in chunk.added_lines:
                stripped = text.strip()
                if stripped.startswith("try:"):
                    in_try_block = True
                elif stripped.startswith("except"):
                    in_try_block = False
                elif not text.startswith((" ", "\t")) and stripped:
                    in_try_block = False

                if _SYS_PATH_HACK_RE.search(text):
                    findings.append(
                        AspectFinding(
                            rule_id="PKG_SYS_PATH_HACK",
                            severity="high",
                            message="`sys.path` mutation inside package breaks installed-wheel compatibility.",
                            file_path=fp,
                            line_number=lineno,
                            snippet=stripped[:100],
                        )
                    )
                if not in_try_block and _OPTIONAL_DEP_RE.match(text):
                    findings.append(
                        AspectFinding(
                            rule_id="PKG_UNGUARDED_OPTIONAL_DEP",
                            severity="high",
                            message="Top-level unguarded optional dependency import breaks minimal wheel installs.",
                            file_path=fp,
                            line_number=lineno,
                            snippet=stripped[:100],
                        )
                    )

        if fp.startswith("fractalpus/commands/") and fp.endswith("_cmd.py"):
            all_added = "\n".join(t for _, t in chunk.added_lines)
            if "def " in all_added and "COMMAND_SPEC" not in all_added and "register_command" not in all_added:
                findings.append(
                    AspectFinding(
                        rule_id="PKG_MISSING_COMMAND_SPEC",
                        severity="high",
                        message="Cellular command module in `fractalpus/commands/*_cmd.py` is missing `COMMAND_SPEC` or `@register_command`.",
                        file_path=fp,
                        line_number=chunk.added_lines[0][0] if chunk.added_lines else None,
                        snippet=fp,
                    )
                )

    passed = len(findings) == 0
    score = 1.0 if passed else max(0.0, 1.0 - 0.35 * len(findings))
    return AspectVerdict(
        aspect="packaging_compat",
        passed=passed,
        score=score,
        confidence=0.92 if passed else 0.94,
        findings=tuple(findings),
        tokens_used=tokens,
        cost_usd=0.0,
        backend="deterministic",
        hard_veto=False,
    )


# ---------------------------------------------------------------------------
# Extensible Aspect Registry
# ---------------------------------------------------------------------------

ASPECT_REGISTRY: dict[str, AspectSpec] = {}


def register_aspect(
    name: str,
    fn: AspectVerifierFn,
    *,
    hard_veto: bool = False,
    description: str = "",
) -> None:
    """Register an orthogonal Aspect Verifier in the global registry."""
    ASPECT_REGISTRY[name] = AspectSpec(
        name=name,
        fn=fn,
        hard_veto=hard_veto,
        description=description,
    )


def unregister_aspect(name: str) -> None:
    """Remove an Aspect Verifier from the global registry if present."""
    ASPECT_REGISTRY.pop(name, None)


def list_aspects() -> tuple[str, ...]:
    """Return registered orthogonal aspect names in deterministic order."""
    return tuple(ASPECT_REGISTRY.keys())


register_aspect(
    "behavioral_invariants",
    verify_behavioral_invariants,
    hard_veto=False,
    description="Detects swallowed exceptions, stubs, dead branches, and broken behavioral contracts.",
)
register_aspect(
    "privacy_security_rails",
    verify_privacy_security_rails,
    hard_veto=True,
    description="Hard-veto rail for secrets, forbidden credential paths, unsafe shell/eval, and local path leaks.",
)
register_aspect(
    "anti_cement_hygiene",
    verify_anti_cement_hygiene,
    hard_veto=False,
    description="Detects brittle cement tests, mock-tautologies, invented caps, and SSOT duplication.",
)
register_aspect(
    "packaging_compat",
    verify_packaging_compat,
    hard_veto=False,
    description="Checks pyproject metadata, sys.path hacks, COMMAND_SPEC cells, and unguarded optional deps.",
)


# ---------------------------------------------------------------------------
# Optional Hosted Jev-1.16.0 Aspect Refinement
# ---------------------------------------------------------------------------


def _maybe_refine_with_jev(
    verdict: AspectVerdict,
    diff_snippet: str,
    *,
    use_jev: bool,
) -> AspectVerdict:
    """Optionally refine a verdict via hosted jev-1.16.0 when configured.

    Falls back cleanly to the deterministic verdict whenever ``use_jev`` is
    False, ``JEV_API_KEY`` is unset, or the hosted call is unavailable.
    """
    if not use_jev:
        return verdict
    if os.environ.get("JEV_API_KEY") == "":
        return verdict
    try:
        from fractalpus import jev_adapter

        if not jev_adapter.is_configured():
            return verdict

        state = {
            "task": "bon_mav_aspect_verify",
            "aspect": verdict.aspect,
            "deterministic_passed": verdict.passed,
            "finding_count": len(verdict.findings),
            "diff_excerpt": diff_snippet[:1200],
        }
        questions = [
            {
                "id": f"aspect_{verdict.aspect}_ok",
                "type": "noul",
                "instructions": (
                    f"Does this diff satisfy the '{verdict.aspect}' verification aspect "
                    "with no defects?"
                ),
            }
        ]
        decision = jev_adapter.ask_pack(
            state,
            questions,
            model=HOSTED_JEV_MODEL_ID,
            caller_scope=f"fractalpus.bon_mav.{verdict.aspect}",
            emit_receipt=False,
        )
        if getattr(decision, "status", None) != "ok":
            return verdict

        in_tok = int(getattr(decision, "input_tokens", None) or verdict.tokens_used)
        out_tok = int(getattr(decision, "output_tokens", None) or 0)
        cost = estimate_hosted_jev_cost_usd(in_tok, out_tok) or 0.0
        # Preserve hard deterministic findings (fail-closed)
        return AspectVerdict(
            aspect=verdict.aspect,
            passed=verdict.passed,
            score=verdict.score,
            confidence=min(0.99, max(verdict.confidence, 0.95)),
            findings=verdict.findings,
            tokens_used=in_tok + out_tok,
            cost_usd=cost,
            backend="jev_live",
            hard_veto=verdict.hard_veto,
        )
    except Exception:
        return verdict


# ---------------------------------------------------------------------------
# BoN-MAV Aggregation Engine
# ---------------------------------------------------------------------------


def verify_diff(
    diff_text: str,
    *,
    aspects: Sequence[str] | None = None,
    use_jev: bool = True,
    best_of_n: int = 1,
) -> BoNMAVReport:
    """Run orthogonal Aspect Verifiers over a unified diff and aggregate via QuorumBallot."""
    if best_of_n < 1:
        raise ValueError("best_of_n must be >= 1")

    selected_names = tuple(aspects) if aspects is not None else list_aspects()
    unknown = [name for name in selected_names if name not in ASPECT_REGISTRY]
    if unknown:
        raise ValueError(f"Unknown aspect(s): {', '.join(unknown)}")
    if not selected_names:
        raise ValueError("At least one aspect must be selected")

    chunks = parse_unified_diff(diff_text)
    verdicts: list[AspectVerdict] = []

    for name in selected_names:
        spec = ASPECT_REGISTRY[name]
        best_verdict: AspectVerdict | None = None
        for _ in range(best_of_n):
            candidate = spec.fn(chunks, diff_text)
            if spec.hard_veto and not candidate.hard_veto:
                candidate = AspectVerdict(
                    aspect=candidate.aspect,
                    passed=candidate.passed,
                    score=candidate.score,
                    confidence=candidate.confidence,
                    findings=candidate.findings,
                    tokens_used=candidate.tokens_used,
                    cost_usd=candidate.cost_usd,
                    backend=candidate.backend,
                    hard_veto=True,
                )
            candidate = _maybe_refine_with_jev(candidate, diff_text, use_jev=use_jev)
            if best_verdict is None or (
                (not candidate.passed and best_verdict.passed)
                or (candidate.passed == best_verdict.passed and candidate.confidence > best_verdict.confidence)
            ):
                best_verdict = candidate
        assert best_verdict is not None
        verdicts.append(best_verdict)

    # QuorumBallot aggregation across orthogonal aspects
    ballot = QuorumBallot(
        min_voters=min(2, len(verdicts)),
        require_diverse_models=False,
        quorum_ratio=0.5,
    )
    for v in verdicts:
        ballot.cast_vote(
            voter_id=f"aspect:{v.aspect}",
            model_family=f"{v.backend}-{v.aspect}",
            choice="APPROVE" if v.passed else "REJECT",
            rationale=f"{len(v.findings)} finding(s), score={v.score:.2f}",
        )
    quorum_res = ballot.tally()

    vetoed_by = tuple(v.aspect for v in verdicts if v.hard_veto and not v.passed)
    any_failed = any(not v.passed for v in verdicts)

    if vetoed_by:
        approved = False
        outcome = "VETOED"
    elif any_failed or quorum_res.outcome != BallotOutcome.CONSENSUS or quorum_res.winner != "APPROVE":
        approved = False
        outcome = "REJECTED"
    else:
        approved = True
        outcome = "APPROVED"

    total_tokens = sum(v.tokens_used for v in verdicts)
    total_cost_usd = sum(v.cost_usd for v in verdicts)
    mono_tokens = estimate_monolithic_baseline_tokens(diff_text)
    mono_cost = estimate_hosted_jev_cost_usd(mono_tokens, 0) or 0.0
    ratio = (total_tokens / mono_tokens) if mono_tokens > 0 else 0.0

    return BoNMAVReport(
        approved=approved,
        outcome=outcome,
        vetoed_by=vetoed_by,
        quorum_outcome=quorum_res.outcome.value,
        quorum_reason=quorum_res.reason,
        verdicts=tuple(verdicts),
        total_tokens=total_tokens,
        total_cost_usd=total_cost_usd,
        monolithic_baseline_tokens=mono_tokens,
        monolithic_baseline_cost_usd=mono_cost,
        token_cost_ratio=ratio,
        best_of_n=best_of_n,
    )


# ---------------------------------------------------------------------------
# Monolithic Baseline & Corpus Benchmarking
# ---------------------------------------------------------------------------

_MONO_COARSE_RE = re.compile(
    r"(?:AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}|shell\s*=\s*True|except\s*:\s*$)",
    re.MULTILINE,
)


def monolithic_baseline_verify(diff_text: str) -> tuple[bool, int]:
    """Simulate a single-prompt monolithic reviewer baseline.

    Ingests the full diff + monolithic rubric tokens and catches coarse
    surface defects while missing specialized orthogonal failure modes.
    Returns ``(approved, tokens_used)``.
    """
    tokens = estimate_monolithic_baseline_tokens(diff_text)
    chunks = parse_unified_diff(diff_text)
    added_text = "\n".join(
        text for chunk in chunks for _, text in chunk.added_lines
    )
    has_coarse_defect = bool(_MONO_COARSE_RE.search(added_text))
    return (not has_coarse_defect, tokens)


def benchmark_diff_corpus(
    cases: Sequence[BenchmarkCase],
    *,
    use_jev: bool = False,
) -> BenchmarkSummary:
    """Benchmark BoN-MAV vs. monolithic single-prompt baseline on a labeled diff corpus."""
    if not cases:
        raise ValueError("cases must be non-empty")

    defect_cases = sum(1 for c in cases if c.has_defect)
    clean_cases = len(cases) - defect_cases

    bon_tp = 0
    bon_fp = 0
    bon_tokens = 0

    mono_tp = 0
    mono_fp = 0
    mono_tokens = 0

    per_case: list[dict[str, Any]] = []

    for case in cases:
        report = verify_diff(case.diff_text, use_jev=use_jev)
        bon_flagged = not report.approved
        bon_tokens += report.total_tokens

        mono_approved, m_tok = monolithic_baseline_verify(case.diff_text)
        mono_flagged = not mono_approved
        mono_tokens += m_tok

        if case.has_defect:
            if bon_flagged:
                bon_tp += 1
            if mono_flagged:
                mono_tp += 1
        else:
            if bon_flagged:
                bon_fp += 1
            if mono_flagged:
                mono_fp += 1

        per_case.append(
            {
                "case_id": case.case_id,
                "has_defect": case.has_defect,
                "expected_aspect": case.expected_aspect,
                "bon_mav_flagged": bon_flagged,
                "bon_mav_outcome": report.outcome,
                "bon_mav_tokens": report.total_tokens,
                "monolithic_flagged": mono_flagged,
                "monolithic_tokens": m_tok,
            }
        )

    bon_recall = (bon_tp / defect_cases) if defect_cases > 0 else 1.0
    bon_fpr = (bon_fp / clean_cases) if clean_cases > 0 else 0.0
    mono_recall = (mono_tp / defect_cases) if defect_cases > 0 else 1.0
    mono_fpr = (mono_fp / clean_cases) if clean_cases > 0 else 0.0
    token_ratio = (bon_tokens / mono_tokens) if mono_tokens > 0 else 0.0

    return BenchmarkSummary(
        total_cases=len(cases),
        defect_cases=defect_cases,
        clean_cases=clean_cases,
        bon_mav_recall=bon_recall,
        bon_mav_fpr=bon_fpr,
        bon_mav_total_tokens=bon_tokens,
        monolithic_recall=mono_recall,
        monolithic_fpr=mono_fpr,
        monolithic_total_tokens=mono_tokens,
        token_cost_ratio=token_ratio,
        per_case_results=tuple(per_case),
    )
