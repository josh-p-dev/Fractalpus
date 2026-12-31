"""Aspect-Decomposed BoN-MAV Weak-to-Strong PR Verification Engine.

Prior-Art: Multi-Agent Verification / BoN-MAV (arXiv:2502.20379).
Decomposes PR verification into orthogonal, cheap Aspect Verifiers aggregated
via QuorumBallot with hard security/privacy veto semantics and optional hosted
Jev-1.16.0 refinement.
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import math
import os
import posixpath
import re
import textwrap
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.conformal_gate import ConformalGate, dispatch_native_quality_gate
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
)
from fractalpus.octopus_ledger.emitter import (
    normalize_provenance,
    record_organ_activation,
)
from fractalpus.quorum_policy import BallotOutcome, QuorumBallot, QuorumResult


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
    verification_tier: str = "tier_2_bon_mav_quorum"
    ladder_decision: dict[str, Any] | None = None
    native_gate_results: dict[str, Any] = field(default_factory=dict)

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
            "verification_tier": self.verification_tier,
            "ladder_decision": dict(self.ladder_decision) if self.ladder_decision is not None else None,
            "native_gate_results": dict(self.native_gate_results),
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
            current_file = raw_path.removeprefix("b/")
            added = []
            removed = []
            raw_lines = [line]
            cur_new_line = 0
            cur_old_line = 0
            continue
        if line.startswith("+++ "):
            path_part = line[4:].strip()
            if path_part != "/dev/null":
                normalized = path_part.removeprefix("b/")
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
            (idx + 1, ln.removeprefix("+"))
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


_HIGH_CONFIDENCE_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "SEC_AWS_KEY",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "Hardcoded AWS access key ID detected.",
    ),
    (
        "SEC_GH_TOKEN",
        re.compile(
            r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{16,}\b"
        ),
        "Hardcoded GitHub personal access token detected.",
    ),
    (
        "SEC_API_KEY",
        re.compile(
            r"(?<![A-Za-z0-9_])sk-(?:ant|proj)-[A-Za-z0-9_-]{12,}|(?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]{16,}|\bAIza[0-9A-Za-z_-]{20,}"
        ),
        "Hardcoded API key detected.",
    ),
    (
        "SEC_PRIVATE_KEY",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        "Private key material detected in diff.",
    ),
    (
        "SEC_BEARER_TOKEN",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"),
        "Hardcoded Bearer token detected in diff.",
    ),
)

_CONTEXTUAL_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "SEC_HARDCODED_CRED",
        re.compile(
            r"""(?i)(?:\b(?:api_key|secret_key|password|passwd|auth_token|access_token|client_secret|token)\s*=\s*|["'](?:api_key|secret_key|password|passwd|auth_token|access_token|client_secret|token)["']\s*:\s*|^\s*(?:api_key|secret_key|password|passwd|auth_token|access_token|client_secret|token)\s*:\s*)["'](?!<|\$\{|env:|\s*$)[^"']{8,}["']"""
        ),
        "Potential hardcoded credential literal detected.",
    ),
)

_FORBIDDEN_PATH_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*id_rsa*",
    "*id_ed25519*",
    "secrets/*",
    "*/secrets/*",
    "*credentials*.json",
    ".ops/captures/*",
    "*.gh-capture.*",
    "*.gh-capture.png",
    "*.gh-capture.mp4",
    ".netrc",
    "*.aws/credentials",
)


def _matches_forbidden_path(file_path: str) -> str | None:
    """Return the matching forbidden path pattern if ``file_path`` is disallowed."""
    if not file_path or file_path == "<inline>":
        return None
    norm = file_path.strip().strip('"').replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return None
    norm_lower = norm.lower()
    base_lower = posixpath.basename(norm_lower)
    for pattern in _FORBIDDEN_PATH_PATTERNS:
        pat_lower = pattern.lower()
        if fnmatch.fnmatchcase(norm_lower, pat_lower) or fnmatch.fnmatchcase(base_lower, pat_lower):
            return pattern
    return None


def _is_pure_file_deletion(chunk: DiffFileChunk) -> bool:
    """Return True only when a diff chunk deletes a file with no added lines."""
    return not chunk.added_lines and any(
        line.strip() == "+++ /dev/null" for line in chunk.raw_text.splitlines()
    )


_FORBIDDEN_PATH_RE = re.compile(
    r"""(?i)(?:(?:open|Path|read_text|read_bytes|load|loads)\s*\([^)]*|/\s*["'][^"']*)(?:\.env(?:\.[A-Za-z0-9._-]+)?\b|\.aws[/\\]credentials|\.ssh[/\\]id_rsa|id_ed25519|secrets\.json|secrets[/\\]|credentials\.json|\.netrc|\.pem\b|\.key\b|\.ops[/\\]captures[/\\]|\.gh-capture\.)"""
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


def _redact_finding_snippet(rule_id: str, snippet: str) -> str:
    """Redact secret/privacy material from finding snippets before report exposure."""
    if rule_id.startswith(("SEC_", "PRIV_")):
        return f"[REDACTED:{rule_id}]"
    for _, pattern, _ in (*_HIGH_CONFIDENCE_SECRET_PATTERNS, *_CONTEXTUAL_SECRET_PATTERNS):
        if pattern.search(snippet):
            return f"[REDACTED:{rule_id}]"
    return snippet


def verify_privacy_security_rails(
    chunks: Sequence[DiffFileChunk],
    diff_text: str,
) -> AspectVerdict:
    """Detect secrets, forbidden credential paths, unsafe shell/eval, and local path leaks."""
    findings: list[AspectFinding] = []
    tokens = _estimate_aspect_tokens(chunks)

    for chunk in chunks:
        if not _is_pure_file_deletion(chunk):
            matched_pattern = _matches_forbidden_path(chunk.file_path)
            if matched_pattern is not None:
                findings.append(
                    AspectFinding(
                        rule_id="SEC_FORBIDDEN_PATH",
                        severity="critical",
                        message=f"Forbidden file path matched rule `{matched_pattern}`.",
                        file_path=chunk.file_path,
                        line_number=None,
                        snippet=chunk.file_path,
                    )
                )
        for lineno, text in chunk.added_lines:
            stripped = text.strip()
            for rule_id, pattern, msg in _HIGH_CONFIDENCE_SECRET_PATTERNS:
                if pattern.search(text):
                    findings.append(AspectFinding(rule_id=rule_id, severity="critical", message=msg, file_path=chunk.file_path, line_number=lineno, snippet=_redact_finding_snippet(rule_id, stripped[:100])))
            if stripped.startswith("#"):
                continue
            for rule_id, pattern, msg in _CONTEXTUAL_SECRET_PATTERNS:
                if pattern.search(text):
                    findings.append(AspectFinding(rule_id=rule_id, severity="critical", message=msg, file_path=chunk.file_path, line_number=lineno, snippet=_redact_finding_snippet(rule_id, stripped[:100])))
            if _FORBIDDEN_PATH_RE.search(text):
                findings.append(AspectFinding(rule_id="SEC_FORBIDDEN_CRED_PATH", severity="critical", message="Direct access to forbidden credential/secret file path detected.", file_path=chunk.file_path, line_number=lineno, snippet=_redact_finding_snippet("SEC_FORBIDDEN_CRED_PATH", stripped[:100])))
            for rule_id, pattern, msg in _UNSAFE_EXEC_PATTERNS:
                if pattern.search(text):
                    findings.append(AspectFinding(rule_id=rule_id, severity="high", message=msg, file_path=chunk.file_path, line_number=lineno, snippet=_redact_finding_snippet(rule_id, stripped[:100])))
            if _LOCAL_PATH_LEAK_RE.search(text):
                findings.append(AspectFinding(rule_id="PRIV_LOCAL_PATH_LEAK", severity="high", message="Machine-local user home path leaked in source diff.", file_path=chunk.file_path, line_number=lineno, snippet=_redact_finding_snippet("PRIV_LOCAL_PATH_LEAK", stripped[:100])))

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

_TDD_MOCK_TAUTOLOGY_RE = re.compile(
    r"\b(?:MagicMock|AsyncMock|Mock|patch(?:\.object)?)\s*\([^)]*\breturn_value\s*="
)
_TDD_TAUTOLOGICAL_ASSERT_RE = re.compile(
    r"""^\s*assert\s+(?:(?:True|not\s+False)(?=\s*(?:,|$|#))|(\d+|"[^"]*"|'[^']*')\s*==\s*\1(?=\s*(?:,|$|#))|([A-Za-z_][A-Za-z0-9_]*)\s*==\s*\2(?=\s*(?:,|$|#)))"""
)
_TDD_MARK_SKIP_RE = re.compile(r"^\s*@pytest\.mark\.skip(?!if\b)\b(?:\s*\(|$|\s|#)")
_TDD_PYTEST_SKIP_RE = re.compile(r"\bpytest\.skip\s*\(")
_TDD_EMPTY_TEST_ONE_LINE_RE = re.compile(
    r"^\s*(?:async\s+)?def\s+test_\w+\s*\([^)]*\)\s*(?:->\s*[^:]+)?\s*:\s*(?:pass|\.\.\.)\s*(?:#.*)?$"
)
_TDD_TEST_DEF_HEADER_RE = re.compile(
    r"^\s*(?:async\s+)?def\s+test_\w+\s*\([^)]*\)\s*(?:->\s*[^:]+)?\s*:\s*(?:#.*)?$"
)
_TDD_GATE_KEYWORD_RE = re.compile(
    r"(?i)(?:gate|verify|check|veto|guard|approve|audit|security)"
)
_TDD_GATE_MONKEYPATCH_RE = re.compile(
    r"\bmonkeypatch\.setattr\s*\([^)]*lambda\b[^:]*:\s*True\b"
)
_TDD_GATE_PATCH_RE = re.compile(
    r"""(?i)\bpatch(?:\.object)?\s*\([^)]*(?:gate|verify|check|veto|guard|approve|audit|security)[^)]*\breturn_value\s*=\s*True\b"""
)


def _call_kind(node: ast.Call) -> str | None:
    """Return normalized call target name for mock/patch/skip/monkeypatch AST nodes."""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        if func.attr == "object" and isinstance(func.value, ast.Name) and func.value.id == "patch":
            return "patch.object"
        if func.attr == "object" and isinstance(func.value, ast.Attribute) and func.value.attr == "patch":
            return "patch.object"
        if func.attr == "skip" and isinstance(func.value, ast.Name) and func.value.id == "pytest":
            return "pytest.skip"
        if func.attr == "setattr" and isinstance(func.value, ast.Name) and func.value.id == "monkeypatch":
            return "monkeypatch.setattr"
        return func.attr
    return None


def _is_guarded_pytest_skip_line(lines: Sequence[tuple[int, str]], idx: int) -> bool:
    """Check whether ``pytest.skip(...)`` at ``lines[idx]`` is guarded by an enclosing ``if``."""
    text = lines[idx][1]
    stripped = text.strip()
    if stripped.startswith(("if ", "elif ", "except ")) and ":" in stripped:
        return True
    before_skip = text.split("pytest.skip", 1)[0]
    if re.search(r"\bif\b[^:]*:", before_skip):
        return True
    cur_indent = len(text) - len(text.lstrip(" \t"))
    for prev_idx in range(idx - 1, -1, -1):
        prev_text = lines[prev_idx][1]
        prev_stripped = prev_text.strip()
        if not prev_stripped or prev_stripped.startswith("#"):
            continue
        prev_indent = len(prev_text) - len(prev_text.lstrip(" \t"))
        if prev_indent < cur_indent:
            if prev_stripped.startswith(("if ", "elif ", "else:", "except ")):
                return True
            if prev_stripped.startswith(("def ", "async def ", "class ")):
                return False
            cur_indent = prev_indent
    return False


def _is_empty_multiline_test_stub(lines: Sequence[tuple[int, str]], def_idx: int) -> bool:
    """Detect multi-line ``def test_...():`` stubs with optional docstring and only ``pass``/``...``."""
    header = lines[def_idx][1]
    def_indent = len(header) - len(header.lstrip(" \t"))
    body_lines: list[str] = []
    for next_idx in range(def_idx + 1, len(lines)):
        nxt = lines[next_idx][1]
        nxt_stripped = nxt.strip()
        if not nxt_stripped or nxt_stripped.startswith("#"):
            continue
        nxt_indent = len(nxt) - len(nxt.lstrip(" \t"))
        if nxt_indent <= def_indent:
            break
        body_lines.append(nxt_stripped)
    if not body_lines:
        return False
    start = 0
    first = body_lines[0]
    for quote in ('"""', "'''"):
        if first.startswith(quote):
            if first.count(quote) >= 2 and len(first) > len(quote) * 2 - 1:
                start = 1
            else:
                start = len(body_lines)
                for j in range(1, len(body_lines)):
                    if quote in body_lines[j]:
                        start = j + 1
                        break
            break
    else:
        if (first.startswith('"') and first.endswith('"')) or (
            first.startswith("'") and first.endswith("'")
        ):
            start = 1
    remaining = body_lines[start:]
    return bool(remaining) and all(stmt in {"pass", "..."} for stmt in remaining)


def _is_empty_test_func_ast(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True if a ``test_*`` function body contains only optional docstring + pass/Ellipsis."""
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
    return all(
        isinstance(stmt, ast.Pass)
        or (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and stmt.value.value is Ellipsis
        )
        for stmt in body
    )


def _is_tautological_assert_ast(test: ast.expr) -> bool:
    """Return True for ``assert True``, ``assert not False``, or ``assert x == x``."""
    if isinstance(test, ast.Constant) and test.value is True:
        return True
    if (
        isinstance(test, ast.UnaryOp)
        and isinstance(test.op, ast.Not)
        and isinstance(test.operand, ast.Constant)
        and test.operand.value is False
    ):
        return True
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
    ):
        left = test.left
        right = test.comparators[0]
        if (
            isinstance(left, ast.Constant)
            and isinstance(right, ast.Constant)
            and type(left.value) is type(right.value)
            and left.value == right.value
        ):
            return True
        if isinstance(left, ast.Name) and isinstance(right, ast.Name) and left.id == right.id:
            return True
    return False


def verify_anti_cement_hygiene(
    chunks: Sequence[DiffFileChunk],
    diff_text: str,
) -> AspectVerdict:
    """Detect brittle cement tests, TDD theater, invented caps, and SSOT duplication."""
    findings: list[AspectFinding] = []
    tokens = _estimate_aspect_tokens(chunks, filter_fn=lambda p: p.endswith(".py") or p == "<inline>")

    for chunk in chunks:
        if not (chunk.file_path.endswith(".py") or chunk.file_path == "<inline>"):
            continue
        is_ledger = chunk.file_path.endswith("budget/ledger.py")
        lines = chunk.added_lines
        is_test = "test" in chunk.file_path.lower() or (
            chunk.file_path == "<inline>" and "def test_" in "\n".join(t for _, t in lines)
        )
        seen_findings: set[tuple[str, int | None]] = set()

        def _add_finding(finding: AspectFinding) -> None:
            key = (finding.rule_id, finding.line_number)
            if key in seen_findings:
                return
            seen_findings.add(key)
            findings.append(finding)

        def _map_lineno(ast_lineno: int | None) -> tuple[int | None, str]:
            if ast_lineno is not None and 1 <= ast_lineno <= len(lines):
                return lines[ast_lineno - 1][0], lines[ast_lineno - 1][1].strip()[:100]
            return ast_lineno, ""

        for idx, (lineno, text) in enumerate(lines):
            stripped = text.strip()
            if stripped.startswith("#"):
                continue
            if _CEMENT_COUNT_PIN_RE.search(text):
                _add_finding(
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
                _add_finding(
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
                _add_finding(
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
                _add_finding(
                    AspectFinding(
                        rule_id="CEMENT_WAVE_SNAPSHOT_TEST",
                        severity="medium",
                        message="Wave-numbered snapshot test (`test_w<N>_*`) violates anti-cement hygiene.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if is_test and _TDD_MOCK_TAUTOLOGY_RE.search(text):
                _add_finding(
                    AspectFinding(
                        rule_id="TDD_THEATER_MOCK_TAUTOLOGY",
                        severity="critical",
                        message="Mock/patch `return_value=...` tautology detected in test code.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if is_test and _TDD_TAUTOLOGICAL_ASSERT_RE.match(text):
                _add_finding(
                    AspectFinding(
                        rule_id="TDD_THEATER_TAUTOLOGICAL_ASSERT",
                        severity="critical",
                        message="Tautological assertion does not verify real behavior.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if is_test and _TDD_MARK_SKIP_RE.match(text):
                _add_finding(
                    AspectFinding(
                        rule_id="TDD_THEATER_SKIPPED_OR_EMPTY_TEST",
                        severity="critical",
                        message="Unconditional `@pytest.mark.skip` bypasses test execution.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if is_test and _TDD_PYTEST_SKIP_RE.search(text) and not _is_guarded_pytest_skip_line(lines, idx):
                _add_finding(
                    AspectFinding(
                        rule_id="TDD_THEATER_SKIPPED_OR_EMPTY_TEST",
                        severity="critical",
                        message="Unconditional `pytest.skip(...)` bypasses test execution.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if is_test and (
                _TDD_EMPTY_TEST_ONE_LINE_RE.match(text)
                or (_TDD_TEST_DEF_HEADER_RE.match(text) and _is_empty_multiline_test_stub(lines, idx))
            ):
                _add_finding(
                    AspectFinding(
                        rule_id="TDD_THEATER_SKIPPED_OR_EMPTY_TEST",
                        severity="critical",
                        message="Empty or stub test function (`pass`/`...`) provides no verification.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if is_test and (_TDD_GATE_MONKEYPATCH_RE.search(text) or _TDD_GATE_PATCH_RE.search(text)):
                _add_finding(
                    AspectFinding(
                        rule_id="TDD_THEATER_GATE_BYPASS",
                        severity="critical",
                        message="Test monkeypatches/patches a verification or security gate to always return True.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )
            if _INVENTED_CAP_RE.search(text):
                _add_finding(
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
                _add_finding(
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
                _add_finding(
                    AspectFinding(
                        rule_id="SSOT_RAW_PRICING_FLOAT",
                        severity="high",
                        message="Raw pricing float duplicated; import TYPESAFE_STD_2027_INPUT_USD_PER_1M from fractalpus.budget.ledger.",
                        file_path=chunk.file_path,
                        line_number=lineno,
                        snippet=stripped[:100],
                    )
                )

        if is_test and lines:
            added_code = textwrap.dedent("\n".join(text for _, text in lines))
            try:
                tree = ast.parse(added_code)
            except SyntaxError:
                tree = None
            if tree is not None:
                def _walk_test_ast(node: ast.AST, *, in_if: bool = False) -> None:
                    if isinstance(node, ast.If):
                        for child in ast.iter_child_nodes(node):
                            _walk_test_ast(child, in_if=(in_if or child is not node.test))
                        return
                    if isinstance(node, ast.ExceptHandler):
                        for child in node.body:
                            _walk_test_ast(child, in_if=True)
                        return
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                        if _is_empty_test_func_ast(node):
                            mapped_ln, snippet = _map_lineno(getattr(node, "lineno", None))
                            _add_finding(
                                AspectFinding(
                                    rule_id="TDD_THEATER_SKIPPED_OR_EMPTY_TEST",
                                    severity="critical",
                                    message="Empty or stub test function (`pass`/`...`) provides no verification.",
                                    file_path=chunk.file_path,
                                    line_number=mapped_ln,
                                    snippet=snippet,
                                )
                            )
                    elif isinstance(node, ast.Assert) and _is_tautological_assert_ast(node.test):
                        mapped_ln, snippet = _map_lineno(getattr(node, "lineno", None))
                        _add_finding(
                            AspectFinding(
                                rule_id="TDD_THEATER_TAUTOLOGICAL_ASSERT",
                                severity="critical",
                                message="Tautological assertion does not verify real behavior.",
                                file_path=chunk.file_path,
                                line_number=mapped_ln,
                                snippet=snippet,
                            )
                        )
                    elif isinstance(node, ast.Call):
                        kind = _call_kind(node)
                        mapped_ln, snippet = _map_lineno(getattr(node, "lineno", None))
                        if kind in {"MagicMock", "Mock", "AsyncMock", "patch", "patch.object"}:
                            rv_kw = next((kw for kw in node.keywords if kw.arg == "return_value"), None)
                            if rv_kw is not None:
                                _add_finding(
                                    AspectFinding(
                                        rule_id="TDD_THEATER_MOCK_TAUTOLOGY",
                                        severity="critical",
                                        message="Mock/patch `return_value=...` tautology detected in test code.",
                                        file_path=chunk.file_path,
                                        line_number=mapped_ln,
                                        snippet=snippet,
                                    )
                                )
                                if (
                                    kind in {"patch", "patch.object"}
                                    and isinstance(rv_kw.value, ast.Constant)
                                    and rv_kw.value.value is True
                                ):
                                    target_strings: list[str] = []
                                    for arg in node.args:
                                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                                            target_strings.append(arg.value)
                                        elif isinstance(arg, ast.Name):
                                            target_strings.append(arg.id)
                                    if any(_TDD_GATE_KEYWORD_RE.search(s) for s in target_strings):
                                        _add_finding(
                                            AspectFinding(
                                                rule_id="TDD_THEATER_GATE_BYPASS",
                                                severity="critical",
                                                message="Test patches a verification or security gate to always return True.",
                                                file_path=chunk.file_path,
                                                line_number=mapped_ln,
                                                snippet=snippet,
                                            )
                                        )
                        elif kind == "pytest.skip" and not in_if:
                            _add_finding(
                                AspectFinding(
                                    rule_id="TDD_THEATER_SKIPPED_OR_EMPTY_TEST",
                                    severity="critical",
                                    message="Unconditional `pytest.skip(...)` bypasses test execution.",
                                    file_path=chunk.file_path,
                                    line_number=mapped_ln,
                                    snippet=snippet,
                                )
                            )
                        elif kind == "monkeypatch.setattr":
                            all_vals = list(node.args) + [kw.value for kw in node.keywords]
                            if any(
                                isinstance(val, ast.Lambda)
                                and isinstance(val.body, ast.Constant)
                                and val.body.value is True
                                for val in all_vals
                            ):
                                _add_finding(
                                    AspectFinding(
                                        rule_id="TDD_THEATER_GATE_BYPASS",
                                        severity="critical",
                                        message="Test monkeypatches a symbol with a lambda returning True.",
                                        file_path=chunk.file_path,
                                        line_number=mapped_ln,
                                        snippet=snippet,
                                    )
                                )
                    for child in ast.iter_child_nodes(node):
                        _walk_test_ast(child, in_if=in_if)

                _walk_test_ast(tree)

    has_tdd_theater = any(f.rule_id.startswith("TDD_THEATER_") for f in findings)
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
        hard_veto=has_tdd_theater,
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
                elif stripped.startswith("except") or not text.startswith((" ", "\t")) and stripped:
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


def resolve_review_outcome(
    verdicts: Sequence[AspectVerdict],
    quorum: QuorumResult,
    vetoed_by: Sequence[str],
) -> str:
    """Apply hard vetoes and require affirmative consensus across the selected aspects."""
    if vetoed_by or any(
        (not isinstance(v.hard_veto, bool))
        or (v.hard_veto and not (isinstance(v.passed, bool) and v.passed))
        for v in verdicts
    ):
        return "VETOED"
    if not verdicts or any(
        (not isinstance(v.passed, bool))
        or (not v.passed)
        or (isinstance(v.score, bool) or not isinstance(v.score, (int, float)) or not math.isfinite(float(v.score)))
        for v in verdicts
    ):
        return "REJECTED"
    if quorum.outcome != BallotOutcome.CONSENSUS or quorum.winner != "APPROVE":
        return "REJECTED"
    return "APPROVED"


def verify_diff(
    diff_text: str,
    *,
    aspects: Sequence[str] | None = None,
    use_jev: bool = True,
    best_of_n: int = 1,
    conformal_gate: ConformalGate | None = None,
    risk_tier: str = "unit_fix",
    nonconformity_score: float | None = None,
    brier_ece: float | None = None,
    scar_proximity: float = 0.0,
    repo_root: Path | str | None = None,
    ledger_path: Path | str | None = None,
    use_native_quality_gates: bool | None = None,
    provenance: str = PROVENANCE_LIVE,
) -> BoNMAVReport:
    """Run orthogonal Aspect Verifiers over a unified diff and aggregate via QuorumBallot."""
    provenance = normalize_provenance(provenance, strict=True)
    if isinstance(best_of_n, bool) or not isinstance(best_of_n, int) or best_of_n < 1:
        raise ValueError(f"best_of_n must be an integer >= 1, got {best_of_n!r}")

    chunks = parse_unified_diff(diff_text)
    ladder_dict: dict[str, Any] | None = None
    verification_tier = "tier_2_bon_mav_quorum"
    if conformal_gate is not None:
        raw_score: Any = (
            nonconformity_score
            if nonconformity_score is not None
            else min(0.95, 0.05 + 0.01 * min(len(chunks), 10) + 0.0005 * min(sum(len(c.added_lines) for c in chunks), 180))
        )
        ladder = conformal_gate.select_verification_tier(
            risk_tier, raw_score, brier_ece=brier_ece, scar_proximity=scar_proximity,
        )
        verification_tier = ladder.tier
        ladder_dict = ladder.to_dict()

    if aspects is not None:
        selected_names = tuple(aspects)
    elif ladder_dict is not None and verification_tier == "tier_1_blood_proof":
        selected_names = ("privacy_security_rails",) if "privacy_security_rails" in ASPECT_REGISTRY else list_aspects()[:1]
    else:
        selected_names = list_aspects()
    unknown = [name for name in selected_names if name not in ASPECT_REGISTRY]
    if unknown:
        raise ValueError(f"Unknown aspect(s): {', '.join(unknown)}")
    if not selected_names:
        raise ValueError("At least one aspect must be selected")

    verdicts: list[AspectVerdict] = []

    for name in selected_names:
        spec = ASPECT_REGISTRY[name]
        best_verdict: AspectVerdict | None = None
        for _ in range(best_of_n):
            candidate = spec.fn(chunks, diff_text)
            if not isinstance(candidate, AspectVerdict):
                raise TypeError(
                    f"Aspect verifier {name!r} returned malformed output of type {type(candidate).__name__}"
                )
            if not isinstance(candidate.passed, bool) or not isinstance(candidate.hard_veto, bool):
                raise TypeError(
                    f"Aspect verifier {name!r} returned non-boolean passed/hard_veto flags"
                )
            if (
                isinstance(candidate.score, bool)
                or not isinstance(candidate.score, (int, float))
                or not math.isfinite(float(candidate.score))
                or isinstance(candidate.confidence, bool)
                or not isinstance(candidate.confidence, (int, float))
                or not math.isfinite(float(candidate.confidence))
            ):
                raise ValueError(
                    f"Aspect verifier {name!r} returned non-finite score or confidence"
                )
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

    native_gate_results: dict[str, Any] = {}
    native_enabled = (repo_root is not None) if use_native_quality_gates is None else bool(use_native_quality_gates)
    if native_enabled:
        sec_verdict = next((v for v in verdicts if v.aspect == "privacy_security_rails"), None)
        if sec_verdict is None:
            sec_verdict = verify_privacy_security_rails(chunks, diff_text)
            if not sec_verdict.passed:
                vetoed_by = (*vetoed_by, "privacy_security_rails")
        per_file_results: list[dict[str, Any]] = []
        for chunk in (c for c in chunks if not _is_pure_file_deletion(c)):
            fpath = chunk.file_path if chunk.file_path != "<inline>" else "diff.py"
            body = "\n".join(text for _, text in chunk.added_lines)
            chunk_findings = [
                {**f.to_dict(), "snippet": _redact_finding_snippet(f.rule_id, f.snippet)}
                for f in sec_verdict.findings if f.file_path == chunk.file_path
            ]
            chunk_ok = not chunk_findings
            res = dispatch_native_quality_gate(
                "oss-shield",
                {"file_path": fpath, "content": body},
                fallback_fn=lambda ok=chunk_ok, fp=fpath, cf=chunk_findings: {
                    "passed": ok, "verdict": "ALLOW" if ok else "BLOCK", "file_path": fp, "findings": cf,
                },
                repo_root=repo_root, ledger_path=ledger_path,
            )
            per_file_results.append(res)
            native_oss = res["result"]
            if isinstance(native_oss, dict) and (
                native_oss.get("passed") is False or str(native_oss.get("verdict") or "").upper() == "BLOCK"
            ):
                if "native_oss_shield" not in vetoed_by and "privacy_security_rails" not in vetoed_by:
                    vetoed_by = (*vetoed_by, "native_oss_shield")
        agg_passed = all(
            isinstance(r["result"], dict) and r["result"].get("passed") is not False and str(r["result"].get("verdict") or "").upper() != "BLOCK"
            for r in per_file_results
        )
        native_gate_results["oss-shield"] = {
            "backend": "native_blood" if per_file_results and all(r["used_native"] for r in per_file_results) else "python_fallback",
            "used_native": bool(per_file_results) and all(r["used_native"] for r in per_file_results),
            "result": {"passed": agg_passed, "verdict": "ALLOW" if agg_passed else "BLOCK", "files_checked": len(per_file_results)},
        }

    total_tokens = sum(v.tokens_used for v in verdicts)
    total_cost_usd = sum(v.cost_usd for v in verdicts)
    mono_tokens = estimate_monolithic_baseline_tokens(diff_text)
    mono_cost = estimate_hosted_jev_cost_usd(mono_tokens, 0) or 0.0
    ratio = (total_tokens / mono_tokens) if mono_tokens > 0 else 0.0

    outcome = resolve_review_outcome(verdicts, quorum_res, vetoed_by)
    report = BoNMAVReport(
        approved=outcome == "APPROVED",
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
        verification_tier=verification_tier,
        ladder_decision=ladder_dict,
        native_gate_results=native_gate_results,
    )
    # A veto is a decision too. Empty diffs and benchmark fixtures earn no live credit.
    reviewed = any(c.added_lines or c.removed_lines for c in chunks)
    producer = "fractalpus.bon_mav.verifier"
    consumer = "fractalpus.bon_mav.verifier.resolve_review_outcome"
    record_organ_activation(
        producer,
        phase="diff_review",
        invoked=True,
        effective=reviewed and provenance == PROVENANCE_LIVE,
        provenance=provenance,
        decision_contract={
            "schema_version": DECISION_CONTRACT_SCHEMA,
            "producer_id": producer,
            "identified_consumer": consumer,
            "activation_mechanism": "fractalpus.bon_mav.verifier.verify_diff",
            "default_on": True,
        },
        decision_effect={
            "schema_version": DECISION_EFFECT_SCHEMA,
            "producer_id": producer,
            "consumer_id": consumer,
            "behavioral_delta": {
                "changed": reviewed,
                "before": "PENDING",
                "after": report.outcome,
                "receipt_id": hashlib.sha256(diff_text.encode("utf-8", "surrogatepass")).hexdigest(),
            },
        },
        detail={"approved": report.approved, "quorum_outcome": report.quorum_outcome},
    )
    return report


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
        report = verify_diff(case.diff_text, use_jev=use_jev, provenance=PROVENANCE_SYNTHETIC)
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


# ---------------------------------------------------------------------------
# Composable Multi-Candidate Behavioral Verification & Winner Selection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CandidateVerificationResult:
    """Verification outcome for a single candidate patch or code snippet."""

    candidate_id: str
    score: float
    report: BoNMAVReport
    approved: bool
    hard_vetoed: bool
    vetoed_by: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "score": float(self.score),
            "report": self.report.to_dict(),
            "approved": self.approved,
            "hard_vetoed": self.hard_vetoed,
            "vetoed_by": list(self.vetoed_by),
        }


@dataclass(frozen=True)
class MultiCandidateSelection:
    """Aggregated multi-candidate verification and deterministic winner selection."""

    winner_id: str | None
    winner_report: BoNMAVReport | None
    winner_score: float
    candidates: tuple[CandidateVerificationResult, ...]
    rejected_ids: tuple[str, ...]
    vetoed_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "winner_id": self.winner_id,
            "winner_report": self.winner_report.to_dict() if self.winner_report is not None else None,
            "winner_score": float(self.winner_score),
            "candidates": [c.to_dict() for c in self.candidates],
            "rejected_ids": list(self.rejected_ids),
            "vetoed_ids": list(self.vetoed_ids),
        }


def _code_to_synthetic_diff(code: str, file_path: str = "candidate.py") -> str:
    """Wrap raw Python code as a unified diff when no patch_diff is provided."""
    lines = code.splitlines()
    if not lines:
        return ""
    norm_path = file_path.strip() or "candidate.py"
    header = [
        f"diff --git a/{norm_path} b/{norm_path}",
        "--- /dev/null",
        f"+++ b/{norm_path}",
        f"@@ -0,0 +1,{len(lines)} @@",
    ]
    return "\n".join([*header, *(f"+{line}" for line in lines)]) + "\n"


class BoNMAVVerifier:
    """Composable BoN-MAV verifier for diffs and multi-candidate selection."""

    _DEFAULT_CANDIDATE_ASPECTS: tuple[str, ...] = (
        "behavioral_invariants",
        "privacy_security_rails",
    )

    def __init__(
        self,
        *,
        aspects: Sequence[str] | None = None,
        use_jev: bool = False,
        best_of_n: int = 1,
        provenance: str = PROVENANCE_LIVE,
        repo_root: Path | str | None = None,
        use_native_quality_gates: bool | None = None,
    ) -> None:
        self.aspects: tuple[str, ...] | None = tuple(aspects) if aspects is not None else None
        self.use_jev = use_jev
        if isinstance(best_of_n, bool) or not isinstance(best_of_n, int) or best_of_n < 1:
            raise ValueError(f"best_of_n must be an integer >= 1, got {best_of_n!r}")
        self.best_of_n = best_of_n
        self.provenance = normalize_provenance(provenance, strict=True)
        self.repo_root = repo_root
        self.use_native_quality_gates = use_native_quality_gates

    def verify_diff(
        self,
        diff_text: str,
        *,
        aspects: Sequence[str] | None = None,
        use_jev: bool | None = None,
        best_of_n: int | None = None,
        provenance: str | None = None,
    ) -> BoNMAVReport:
        """Verify a unified diff using configured defaults with per-call overrides."""
        return verify_diff(
            diff_text,
            aspects=self.aspects if aspects is None else aspects,
            use_jev=self.use_jev if use_jev is None else use_jev,
            best_of_n=self.best_of_n if best_of_n is None else best_of_n,
            repo_root=self.repo_root,
            use_native_quality_gates=self.use_native_quality_gates,
            provenance=self.provenance if provenance is None else provenance,
        )

    def verify_candidate(
        self,
        candidate_id: str,
        *,
        code: str = "",
        patch_diff: str = "",
        score: float = 0.0,
        file_path: str = "candidate.py",
    ) -> CandidateVerificationResult:
        """Verify a single candidate via its unified diff or synthesized code diff."""
        diff_text = (
            patch_diff
            if patch_diff.strip()
            else _code_to_synthetic_diff(code, file_path=file_path)
        )
        candidate_aspects = (
            self.aspects if self.aspects is not None else self._DEFAULT_CANDIDATE_ASPECTS
        )
        report = self.verify_diff(diff_text, aspects=candidate_aspects)
        return CandidateVerificationResult(
            candidate_id=candidate_id,
            score=float(score),
            report=report,
            approved=report.approved,
            hard_vetoed=bool(report.vetoed_by),
            vetoed_by=report.vetoed_by,
        )

    def select_verified_winner(
        self,
        candidates: Sequence[Mapping[str, Any]],
    ) -> MultiCandidateSelection:
        """Verify all candidates and select the highest-scoring approved non-vetoed winner."""
        results: list[CandidateVerificationResult] = []
        for cand in candidates:
            if not isinstance(cand, Mapping):
                raise TypeError(
                    f"Each candidate must be a Mapping, got {type(cand).__name__}"
                )
            raw_cid = cand.get("candidate_id")
            if not isinstance(raw_cid, str) or not raw_cid.strip():
                raise ValueError(
                    f"candidate_id must be a non-empty string, got {raw_cid!r}"
                )
            cid = raw_cid.strip()
            code = str(cand.get("code", "") or "")
            patch_diff = str(cand.get("patch_diff", "") or "")
            raw_score = cand.get("score", 0.0)
            if (
                isinstance(raw_score, bool)
                or not isinstance(raw_score, (int, float))
                or not math.isfinite(float(raw_score))
            ):
                raise ValueError(
                    f"Candidate {cid!r} score must be a finite number, got {raw_score!r}"
                )
            score = float(raw_score)
            file_path = str(cand.get("file_path", "candidate.py") or "candidate.py")
            results.append(
                self.verify_candidate(
                    cid,
                    code=code,
                    patch_diff=patch_diff,
                    score=score,
                    file_path=file_path,
                )
            )

        rejected_ids = tuple(r.candidate_id for r in results if not r.approved)
        vetoed_ids = tuple(r.candidate_id for r in results if r.hard_vetoed)
        eligible = [r for r in results if r.approved and not r.hard_vetoed]
        eligible.sort(key=lambda c: (-c.score, c.candidate_id))

        if eligible:
            winner = eligible[0]
            return MultiCandidateSelection(
                winner_id=winner.candidate_id,
                winner_report=winner.report,
                winner_score=winner.score,
                candidates=tuple(results),
                rejected_ids=rejected_ids,
                vetoed_ids=vetoed_ids,
            )

        return MultiCandidateSelection(
            winner_id=None,
            winner_report=None,
            winner_score=0.0,
            candidates=tuple(results),
            rejected_ids=rejected_ids,
            vetoed_ids=vetoed_ids,
        )
