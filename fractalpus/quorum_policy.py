"""Fail-closed quorum, freshness, policy, and integrity primitives.

This module provides four standalone, stdlib-only governance primitives:

1. :class:`FreshnessGate` — ``$0`` streaming SHA-256 content-hash verification.
2. :class:`QuorumBallot` — blind, diverse-model, fail-closed quorum voting.
3. :class:`PolicyGate` — structured-argument path and command authorization.
4. :class:`IntegrityCheck` — AST-aware Python stub/TODO scanning and strict
   ISO-8601 UTC timestamp validation.
"""

from __future__ import annotations

import ast
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import fnmatch
import hashlib
import hmac
import io
import math
import os
from pathlib import Path
import re
import threading
import tokenize

__all__ = [
    "ArenaDiversityCheck",
    "BallotOutcome",
    "FreshnessGate",
    "FreshnessResult",
    "FreshnessStatus",
    "IntegrityCheck",
    "IntegrityIssue",
    "IntegrityReport",
    "PolicyDecision",
    "PolicyGate",
    "QuorumBallot",
    "QuorumResult",
    "Vote",
    "parse_utc_timestamp",
    "validate_utc_timestamp",
    "verify_arena_task_diversity",
]

_HASH_CHUNK_SIZE = 65536
_SHELL_EXECUTABLES = frozenset(
    {"sh", "bash", "zsh", "dash", "ksh", "cmd", "powershell", "pwsh"}
)
_SHELL_METACHAR_TOKENS = ("&&", "||", "$(", ";", "|", "`", "\n", "\r")
_TODO_RE = re.compile(r"\b(TODO|FIXME)\s*:", re.IGNORECASE)
_UTC_ISO_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(Z|[+-]00:00)\Z"
)
_TYPING_MODULES = frozenset({"typing", "typing_extensions"})
_ABC_MODULES = frozenset({"abc"})


def _canonical_model_family(raw: str) -> str:
    """Normalize a model identifier to its canonical model-family prefix."""
    text = raw.strip().lower()
    if text.startswith("gemini"):
        return "gemini"
    if text.startswith("gpt"):
        return "gpt"
    if text.startswith("claude") or text.startswith("anthropic"):
        return "claude"
    if text.startswith("llama"):
        return "llama"
    if text.startswith("mistral"):
        return "mistral"
    if text.startswith("qwen"):
        return "qwen"
    if text.startswith("deepseek"):
        return "deepseek"
    return re.split(r"[-_:/\s]", text, maxsplit=1)[0]


class FreshnessStatus(str, Enum):
    """Outcome status for :class:`FreshnessGate` checks."""

    FRESH = "FRESH"
    STALE = "STALE"
    MISSING = "MISSING"


@dataclass(frozen=True)
class FreshnessResult:
    """Result of a content-hash freshness check."""

    status: FreshnessStatus
    path: str
    expected_hash: str
    actual_hash: str | None


class FreshnessGate:
    """Zero-cost SHA-256 content-hash freshness gate."""

    @staticmethod
    def compute_hash(path: Path | str) -> str:
        """Compute the lowercase hex SHA-256 digest of a regular file.

        Reads the file in 64 KiB chunks. Raises :class:`FileNotFoundError`
        if ``path`` does not exist or is not a regular file.
        """
        target = Path(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found or not a regular file: {target}")
        digest = hashlib.sha256()
        with target.open("rb") as handle:
            while chunk := handle.read(_HASH_CHUNK_SIZE):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def check(path: Path | str, expected_hash: str) -> FreshnessResult:
        """Compare a file's SHA-256 digest against ``expected_hash``."""
        target = Path(path)
        expected_norm = expected_hash.strip().lower()
        if not target.is_file():
            return FreshnessResult(
                status=FreshnessStatus.MISSING,
                path=os.fspath(target),
                expected_hash=expected_norm,
                actual_hash=None,
            )
        actual = FreshnessGate.compute_hash(target)
        status = (
            FreshnessStatus.FRESH
            if hmac.compare_digest(actual, expected_norm)
            else FreshnessStatus.STALE
        )
        return FreshnessResult(
            status=status,
            path=os.fspath(target),
            expected_hash=expected_norm,
            actual_hash=actual,
        )


class BallotOutcome(str, Enum):
    """Outcome status for :class:`QuorumBallot` tallies."""

    CONSENSUS = "CONSENSUS"
    ESCALATE = "ESCALATE"


@dataclass(frozen=True)
class Vote:
    """Single immutable ballot cast by a voter."""

    voter_id: str
    model_family: str
    choice: str
    rationale: str = ""


@dataclass(frozen=True)
class QuorumResult:
    """Aggregate result produced by :meth:`QuorumBallot.tally`."""

    outcome: BallotOutcome
    winner: str | None
    tallies: dict[str, int]
    reason: str
    model_families: frozenset[str]


class QuorumBallot:
    """Blind, diverse-model, fail-closed quorum ballot.

    Individual votes are stored privately in ``self._votes`` and are not
    exposed prior to calling :meth:`tally`.
    """

    def __init__(
        self,
        min_voters: int = 2,
        require_diverse_models: bool = True,
        quorum_ratio: float = 0.5,
    ) -> None:
        if isinstance(min_voters, bool) or not isinstance(min_voters, int) or min_voters < 1:
            raise ValueError("min_voters must be a strict int >= 1")
        if not isinstance(require_diverse_models, bool):
            raise TypeError("require_diverse_models must be a bool")
        if (
            isinstance(quorum_ratio, bool)
            or not isinstance(quorum_ratio, (int, float))
            or not math.isfinite(quorum_ratio)
            or not (0.0 <= float(quorum_ratio) <= 1.0)
        ):
            raise ValueError("quorum_ratio must be a finite float in [0.0, 1.0]")

        self.min_voters = min_voters
        self.require_diverse_models = require_diverse_models
        self.quorum_ratio = float(quorum_ratio)
        self._votes: dict[str, Vote] = {}
        self._sealed: bool = False
        self._lock = threading.RLock()

    def record_vote(self, vote: Vote) -> None:
        """Validate and record a :class:`Vote`.

        Raises :class:`ValueError` if required string fields are blank or if
        ``vote.voter_id`` (stripped, case-sensitive) has already voted.
        """
        if not isinstance(vote, Vote):
            raise TypeError("vote must be a Vote instance")
        if not isinstance(vote.voter_id, str) or not vote.voter_id.strip():
            raise ValueError("vote.voter_id must be a non-empty string")
        if not isinstance(vote.model_family, str) or not vote.model_family.strip():
            raise ValueError("vote.model_family must be a non-empty string")
        if not isinstance(vote.choice, str) or not vote.choice.strip():
            raise ValueError("vote.choice must be a non-empty string")
        if not isinstance(vote.rationale, str):
            raise ValueError("vote.rationale must be a string")

        voter_key = vote.voter_id.strip()
        normalized_vote = Vote(
            voter_id=voter_key,
            model_family=vote.model_family.strip(),
            choice=vote.choice.strip(),
            rationale=vote.rationale,
        )
        with self._lock:
            if self._sealed:
                raise RuntimeError("ballot is sealed after tally(); no further votes accepted")
            if voter_key in self._votes:
                raise ValueError(f"duplicate voter_id: {voter_key!r}")
            self._votes[voter_key] = normalized_vote

    def cast_vote(
        self,
        voter_id: str,
        model_family: str,
        choice: str,
        rationale: str = "",
    ) -> Vote:
        """Construct, record, and return a normalized :class:`Vote`."""
        if not isinstance(voter_id, str):
            raise ValueError("voter_id must be a non-empty string")
        if not isinstance(model_family, str):
            raise ValueError("model_family must be a non-empty string")
        if not isinstance(choice, str):
            raise ValueError("choice must be a non-empty string")
        if not isinstance(rationale, str):
            raise ValueError("rationale must be a string")

        vote = Vote(
            voter_id=voter_id.strip(),
            model_family=model_family.strip(),
            choice=choice.strip(),
            rationale=rationale,
        )
        self.record_vote(vote)
        return vote

    def tally(self) -> QuorumResult:
        """Tally recorded votes fail-closed and return a :class:`QuorumResult`."""
        with self._lock:
            self._sealed = True
            votes_snapshot = tuple(self._votes.values())

        model_families = frozenset(
            _canonical_model_family(vote.model_family) for vote in votes_snapshot
        )
        tallies: dict[str, int] = {}
        for vote in votes_snapshot:
            choice = vote.choice.strip()
            tallies[choice] = tallies.get(choice, 0) + 1

        total_votes = len(votes_snapshot)
        if total_votes < self.min_voters:
            return QuorumResult(
                outcome=BallotOutcome.ESCALATE,
                winner=None,
                tallies=tallies,
                reason=f"insufficient_voters: {total_votes} < {self.min_voters}",
                model_families=model_families,
            )

        if self.require_diverse_models and len(model_families) < 2:
            return QuorumResult(
                outcome=BallotOutcome.ESCALATE,
                winner=None,
                tallies=tallies,
                reason=(
                    f"homogeneous_model_panel_rejected: {len(model_families)} < 2"
                ),
                model_families=model_families,
            )

        ranked = sorted(tallies.items(), key=lambda item: (-item[1], item[0]))
        if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
            tied = ", ".join(
                f"{choice}={count}" for choice, count in ranked if count == ranked[0][1]
            )
            return QuorumResult(
                outcome=BallotOutcome.ESCALATE,
                winner=None,
                tallies=tallies,
                reason=f"tie_escalated: {tied}",
                model_families=model_families,
            )

        top_choice, top_count = ranked[0]
        if not (top_count / total_votes > self.quorum_ratio):
            return QuorumResult(
                outcome=BallotOutcome.ESCALATE,
                winner=None,
                tallies=tallies,
                reason=(
                    f"quorum_ratio_not_met: {top_count}/{total_votes}"
                    f" <= {self.quorum_ratio}"
                ),
                model_families=model_families,
            )

        return QuorumResult(
            outcome=BallotOutcome.CONSENSUS,
            winner=top_choice,
            tallies=tallies,
            reason=f"consensus_reached: {top_choice} ({top_count}/{total_votes})",
            model_families=model_families,
        )


@dataclass(frozen=True)
class ArenaDiversityCheck:
    """Result of an arena task diversity and canary-deduplication check."""

    admitted: bool
    reason: str
    canary_hash: str
    quorum_result: QuorumResult | None
    model_families: frozenset[str]


def verify_arena_task_diversity(
    canary_hash: str,
    known_canary_hashes: Collection[str],
    votes: Sequence[Vote],
    *,
    min_voters: int = 2,
    quorum_ratio: float = 0.5,
    expected_choice: str = "APPROVE",
) -> ArenaDiversityCheck:
    """Verify arena task canary uniqueness and diverse-model quorum consensus."""
    if not isinstance(canary_hash, str) or not canary_hash.strip():
        return ArenaDiversityCheck(
            admitted=False,
            reason="invalid_canary_hash",
            canary_hash="",
            quorum_result=None,
            model_families=frozenset(),
        )

    norm_canary = canary_hash.strip().lower()
    norm_known = {
        h.strip().lower()
        for h in known_canary_hashes
        if isinstance(h, str) and h.strip()
    }
    if norm_canary in norm_known:
        return ArenaDiversityCheck(
            admitted=False,
            reason="duplicate_canary_hash",
            canary_hash=norm_canary,
            quorum_result=None,
            model_families=frozenset(),
        )

    ballot = QuorumBallot(
        min_voters=min_voters,
        require_diverse_models=True,
        quorum_ratio=quorum_ratio,
    )
    for vote in votes:
        try:
            ballot.record_vote(vote)
        except (TypeError, ValueError) as exc:
            return ArenaDiversityCheck(
                admitted=False,
                reason=f"invalid_vote:{exc}",
                canary_hash=norm_canary,
                quorum_result=None,
                model_families=frozenset(),
            )

    result = ballot.tally()
    if result.outcome != BallotOutcome.CONSENSUS:
        return ArenaDiversityCheck(
            admitted=False,
            reason=f"quorum_rejected:{result.reason}",
            canary_hash=norm_canary,
            quorum_result=result,
            model_families=result.model_families,
        )
    if result.winner != expected_choice:
        return ArenaDiversityCheck(
            admitted=False,
            reason=f"unexpected_winner:{result.winner}",
            canary_hash=norm_canary,
            quorum_result=result,
            model_families=result.model_families,
        )

    return ArenaDiversityCheck(
        admitted=True,
        reason=result.reason,
        canary_hash=norm_canary,
        quorum_result=result,
        model_families=result.model_families,
    )


@dataclass(frozen=True)
class PolicyDecision:
    """Decision returned by :class:`PolicyGate` authorization checks."""

    allowed: bool
    reason: str
    resolved_target: str | None = None


def _normalize_command_name(executable: str) -> str:
    """Return lowercase executable basename with any trailing ``.exe`` removed."""
    name = os.path.basename(executable).strip().lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


class PolicyGate:
    """Non-bypassable structured-argument path and command authorization gate.

    Free-text ``context`` arguments are accepted for caller ergonomics only and
    are never inspected for authorization decisions.
    """

    def __init__(
        self,
        allowed_roots: Sequence[Path | str],
        allowed_commands: Collection[str],
        denied_patterns: Sequence[str] = (),
    ) -> None:
        normalized_roots: list[tuple[str, str]] = []
        for root in allowed_roots:
            resolved = os.path.realpath(os.fspath(root))
            normalized_roots.append((resolved, os.path.normcase(resolved)))
        self._allowed_roots = tuple(normalized_roots)

        self._allowed_commands = frozenset(
            _normalize_command_name(cmd)
            for cmd in allowed_commands
            if isinstance(cmd, str) and cmd.strip()
        )
        self._denied_patterns = tuple(
            pat.strip() for pat in denied_patterns if isinstance(pat, str) and pat.strip()
        )

    def check_path(self, path: Path | str, context: str = "") -> PolicyDecision:
        """Authorize a filesystem path against allowed roots and denied patterns."""
        del context  # Free-text context must never influence authorization.

        if not isinstance(path, (str, os.PathLike)):
            return PolicyDecision(False, "invalid_path_type", None)

        raw_path = os.fspath(path)
        if not isinstance(raw_path, str):
            return PolicyDecision(False, "invalid_path_type", None)
        if "\x00" in raw_path:
            return PolicyDecision(False, "path_contains_nul_byte", None)
        if not raw_path.strip():
            return PolicyDecision(False, "empty_path", None)

        resolved_target = os.path.realpath(raw_path)
        norm_target = os.path.normcase(resolved_target)

        matched_root: str | None = None
        for raw_root, norm_root in self._allowed_roots:
            try:
                if os.path.commonpath([norm_root, norm_target]) == norm_root:
                    matched_root = raw_root
                    break
            except ValueError:
                continue

        if matched_root is None:
            return PolicyDecision(False, "path_outside_allowed_roots", resolved_target)

        rel_posix = os.path.relpath(resolved_target, matched_root).replace("\\", "/").lower()
        full_posix = resolved_target.replace("\\", "/").lower()
        basename = os.path.basename(resolved_target).lower()
        parts = [part for part in rel_posix.split("/") if part and part != "."]

        for pat in self._denied_patterns:
            pat_norm = pat.replace("\\", "/").lower()
            if "/" in pat_norm:
                is_abs_pattern = pat_norm.startswith("/") or (
                    len(pat_norm) >= 3
                    and pat_norm[0].isalpha()
                    and pat_norm[1:3] == ":/"
                )
                if is_abs_pattern:
                    matched = (
                        fnmatch.fnmatchcase(full_posix, pat_norm)
                        or full_posix == pat_norm
                        or full_posix.startswith(f"{pat_norm}/")
                    )
                else:
                    matched = (
                        fnmatch.fnmatchcase(rel_posix, pat_norm)
                        or fnmatch.fnmatchcase(rel_posix, f"*/{pat_norm}")
                        or fnmatch.fnmatchcase(f"/{rel_posix}", pat_norm)
                        or rel_posix == pat_norm
                        or rel_posix.endswith(f"/{pat_norm}")
                        or rel_posix.startswith(f"{pat_norm}/")
                        or f"/{pat_norm}/" in rel_posix
                    )
            else:
                matched = fnmatch.fnmatchcase(basename, pat_norm) or any(
                    fnmatch.fnmatchcase(part, pat_norm) for part in parts
                )

            if matched:
                return PolicyDecision(
                    False,
                    f"path_matches_denied_pattern:{pat}",
                    resolved_target,
                )

        return PolicyDecision(True, "path_allowed", resolved_target)

    def check_command(self, argv: Sequence[str], context: str = "") -> PolicyDecision:
        """Authorize a structured argv sequence against command allowlists."""
        del context  # Free-text context must never influence authorization.

        if isinstance(argv, (str, bytes, bytearray)) or not isinstance(argv, Sequence):
            return PolicyDecision(False, "invalid_argv_type", None)
        if len(argv) == 0:
            return PolicyDecision(False, "empty_argv", None)

        for arg in argv:
            if not isinstance(arg, str):
                return PolicyDecision(False, "non_string_argv_element", None)
            if "\x00" in arg:
                return PolicyDecision(False, "argv_contains_nul_byte", None)

        executable = argv[0]
        if not executable.strip():
            return PolicyDecision(False, "empty_executable", None)

        cmd_norm = _normalize_command_name(executable)
        if cmd_norm not in self._allowed_commands:
            if cmd_norm in _SHELL_EXECUTABLES:
                return PolicyDecision(
                    False, f"shell_executable_denied:{cmd_norm}", executable
                )
            return PolicyDecision(
                False, f"command_not_allowlisted:{cmd_norm}", executable
            )

        for arg in argv:
            for token in _SHELL_METACHAR_TOKENS:
                if token in arg:
                    return PolicyDecision(
                        False, "shell_metacharacter_denied", executable
                    )

        return PolicyDecision(True, f"command_allowed:{cmd_norm}", cmd_norm)


@dataclass(frozen=True)
class IntegrityIssue:
    """Single integrity finding reported by :class:`IntegrityCheck`."""

    kind: str
    line: int
    detail: str


@dataclass(frozen=True)
class IntegrityReport:
    """Result of scanning Python source with :class:`IntegrityCheck`."""

    passed: bool
    issues: tuple[IntegrityIssue, ...]


class _ImportTracker:
    """Tracks imported aliases for typing Protocol, overload, and abstractmethod."""

    def __init__(self, tree: ast.AST) -> None:
        self.protocol_names: set[str] = set()
        self.overload_names: set[str] = set()
        self.abstractmethod_names: set[str] = set()
        self.typing_modules: set[str] = set()
        self.abc_modules: set[str] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".")[0]
                    if alias.name in _TYPING_MODULES:
                        self.typing_modules.add(bound)
                    elif alias.name in _ABC_MODULES:
                        self.abc_modules.add(bound)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                if node.module in _TYPING_MODULES:
                    for alias in node.names:
                        bound = alias.asname or alias.name
                        if alias.name == "Protocol":
                            self.protocol_names.add(bound)
                        elif alias.name == "overload":
                            self.overload_names.add(bound)
                elif node.module in _ABC_MODULES:
                    for alias in node.names:
                        bound = alias.asname or alias.name
                        if alias.name == "abstractmethod":
                            self.abstractmethod_names.add(bound)

    def _matches_symbol(
        self,
        expr: ast.expr,
        direct_names: set[str],
        module_names: set[str],
        attr_name: str,
    ) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in direct_names
        if isinstance(expr, ast.Attribute) and expr.attr == attr_name:
            return isinstance(expr.value, ast.Name) and expr.value.id in module_names
        return False

    def is_protocol_base(self, base: ast.expr) -> bool:
        target = base.value if isinstance(base, ast.Subscript) else base
        return self._matches_symbol(
            target, self.protocol_names, self.typing_modules, "Protocol"
        )

    def is_exempt_decorator(self, decorator: ast.expr) -> bool:
        if self._matches_symbol(
            decorator, self.overload_names, self.typing_modules, "overload"
        ):
            return True
        return self._matches_symbol(
            decorator,
            self.abstractmethod_names,
            self.abc_modules,
            "abstractmethod",
        )


def _is_docstring_expr(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _is_bare_ellipsis(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    )


def _is_not_implemented_error(exc: ast.expr | None) -> bool:
    if exc is None:
        return False
    if isinstance(exc, ast.Name) and exc.id == "NotImplementedError":
        return True
    if (
        isinstance(exc, ast.Call)
        and isinstance(exc.func, ast.Name)
        and exc.func.id == "NotImplementedError"
    ):
        return True
    return False


def _iter_scoped_nodes(stmts: Sequence[ast.stmt]):
    """Yield statements within a function scope without entering nested scopes."""
    stack: list[ast.AST] = list(reversed(stmts))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        children = list(ast.iter_child_nodes(node))
        stack.extend(reversed(children))


class IntegrityCheck:
    """AST-aware Python source integrity scanner and strict UTC parser."""

    @staticmethod
    def check_python_source(
        source: str, filename: str = "<string>"
    ) -> IntegrityReport:
        """Inspect Python source for concrete stubs, NotImplementedError, and TODOs."""
        try:
            tree = ast.parse(source, filename=filename)
        except SyntaxError as exc:
            issue = IntegrityIssue("syntax_error", exc.lineno or 1, str(exc.msg))
            return IntegrityReport(passed=False, issues=(issue,))

        tracker = _ImportTracker(tree)
        issues: list[IntegrityIssue] = []

        def visit_body(stmts: Sequence[ast.stmt], *, in_protocol: bool) -> None:
            for stmt in stmts:
                if isinstance(stmt, ast.ClassDef):
                    is_proto = in_protocol or any(
                        tracker.is_protocol_base(base) for base in stmt.bases
                    )
                    visit_body(stmt.body, in_protocol=is_proto)
                elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    is_exempt = in_protocol or any(
                        tracker.is_exempt_decorator(dec)
                        for dec in stmt.decorator_list
                    )
                    if not is_exempt:
                        body = list(stmt.body)
                        if body and _is_docstring_expr(body[0]):
                            body = body[1:]

                        if len(body) == 1 and isinstance(body[0], ast.Pass):
                            issues.append(
                                IntegrityIssue(
                                    "stub_pass",
                                    body[0].lineno,
                                    f"concrete function {stmt.name!r} has pass-only body",
                                )
                            )

                        for inner in _iter_scoped_nodes(body):
                            if isinstance(inner, ast.stmt) and _is_bare_ellipsis(inner):
                                issues.append(
                                    IntegrityIssue(
                                        "stub_ellipsis",
                                        inner.lineno,
                                        f"concrete function {stmt.name!r} contains bare ellipsis",
                                    )
                                )
                            elif isinstance(inner, ast.Raise) and _is_not_implemented_error(
                                inner.exc
                            ):
                                issues.append(
                                    IntegrityIssue(
                                        "not_implemented_error",
                                        inner.lineno,
                                        f"concrete function {stmt.name!r} raises NotImplementedError",
                                    )
                                )

                    visit_body(stmt.body, in_protocol=False)
                else:
                    for child in ast.iter_child_nodes(stmt):
                        if isinstance(
                            child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
                        ):
                            visit_body([child], in_protocol=False)

        visit_body(tree.body, in_protocol=False)

        try:
            tokens = tokenize.generate_tokens(io.StringIO(source).readline)
            for tok_type, tok_str, start, _, _ in tokens:
                if tok_type == tokenize.COMMENT and _TODO_RE.search(tok_str):
                    issues.append(
                        IntegrityIssue("todo_comment", start[0], tok_str.strip())
                    )
        except tokenize.TokenError as exc:
            line = exc.args[1][0] if len(exc.args) > 1 and isinstance(exc.args[1], tuple) else 1
            issues.append(IntegrityIssue("token_error", line, str(exc.args[0])))

        issues.sort(key=lambda item: (item.line, item.kind, item.detail))
        return IntegrityReport(passed=len(issues) == 0, issues=tuple(issues))

    @staticmethod
    def parse_utc_timestamp(timestamp: str) -> datetime:
        """Parse a strict ISO-8601 UTC timestamp string into a UTC ``datetime``.

        Rejects naive timestamps, non-UTC offsets, date-only strings, space
        separators, and surrounding whitespace.
        """
        if not isinstance(timestamp, str):
            raise ValueError(f"Invalid strict ISO-8601 UTC timestamp: {timestamp!r}")
        match = _UTC_ISO_RE.match(timestamp)
        if match is None:
            raise ValueError(f"Invalid strict ISO-8601 UTC timestamp: {timestamp!r}")
        base_dt, frac, tz_part = match.groups()
        # Python 3.10 datetime.fromisoformat only accepts 0, 3, or 6 fractional digits.
        frac_norm = f".{frac.ljust(6, '0')}" if frac is not None else ""
        tz_norm = "+00:00" if tz_part == "Z" else tz_part
        normalized = f"{base_dt}{frac_norm}{tz_norm}"
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
            raise ValueError(f"Timestamp is not UTC: {timestamp!r}")
        return dt.astimezone(timezone.utc)

    @staticmethod
    def validate_utc_timestamp(timestamp: str) -> bool:
        """Return ``True`` if ``timestamp`` is a valid strict ISO-8601 UTC string."""
        try:
            IntegrityCheck.parse_utc_timestamp(timestamp)
        except ValueError:
            return False
        return True


parse_utc_timestamp = IntegrityCheck.parse_utc_timestamp
validate_utc_timestamp = IntegrityCheck.validate_utc_timestamp
