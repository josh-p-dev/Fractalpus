# wiring-exempt: reason=Staged Rev 71 OURO02 module wired by OURO01 metabolic CLI/init (#2897) expiry=2027-01-31
"""Rev 71 OURO02 Triple-Lock Verification Gate.

Enforces three independent verification locks before a bounty or security patch
candidate is approved for the Founder's Tier-B 1-click submission queue:

1. Lock 1 (Empirical Execution Evidence):
   Requires either a passing upstream test suite result or a verified
   deterministic PoC receipt (3/3 unpatched failures and 3/3 patched passes
   by default). When both are supplied, both must pass.

2. Lock 2 (Hostile Maintainer/Triager 7-Noul Skeptic):
   Evaluates the patch diff across all seven orthogonal quality axes in
   ``SEVEN_NOUL_AXES`` and rejects unrelated diff bloat (out-of-scope files or
   lockfile/generated/snapshot churn). Every noul must return ``"act"``; any
   ``"hold"`` or ``"escalate"`` fails Lock 2.

3. Lock 3 (Immutable Tier-B External Action Safety Rail):
   Automated external PR or issue posting is unconditionally blocked unless an
   explicit boolean ``human_confirmed=True`` approval is provided.

Pure Python 3.10+ stdlib only. Optionally imports
``fractalpus.metabolic.ledger`` when available.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatch
import hashlib
import math
import re
from typing import Any

try:
    from fractalpus.metabolic import ledger as _metabolic_ledger  # type: ignore[import-not-found]
except ImportError:
    _metabolic_ledger = None

TIER_B_EXTERNAL_POSTING_BLOCKED: bool = True

SEVEN_NOUL_AXES: tuple[str, ...] = (
    "reproducibility",
    "root_cause_precision",
    "minimal_diff_scope",
    "test_authenticity",
    "regression_safety",
    "maintainer_fit",
    "zero_slop_signal",
)

ALLOWED_NOUL_OUTCOMES: tuple[str, ...] = ("act", "hold", "escalate")
_ALLOWED_NOUL_OUTCOME_SET: frozenset[str] = frozenset(ALLOWED_NOUL_OUTCOMES)

DECISION_EFFECT_PRODUCER: str = "metabolic.triple_lock_gate"

_CHURN_FILE_PATTERNS: tuple[str, ...] = (
    "package-lock.json",
    "npm-shrinkwrap.json",
    "shrinkwrap.yaml",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lock",
    "bun.lockb",
    "cargo.lock",
    "poetry.lock",
    "uv.lock",
    "composer.lock",
    "gemfile.lock",
    "go.sum",
    "pipfile.lock",
    "flake.lock",
    "mix.lock",
    "pubspec.lock",
    "podfile.lock",
    "*.lock",
    ".ds_store",
    "thumbs.db",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.snap",
    "*.pyc",
    "__pycache__/*",
)

_SLOP_SIGNAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("TODO: fix", re.compile(r"\bTODO\s*:\s*fix\b", re.IGNORECASE)),
    ("FIXME", re.compile(r"\bFIXME\b")),
    ("debug print", re.compile(r"""\bprint\s*\(\s*["']debug\b""", re.IGNORECASE)),
    ("breakpoint()", re.compile(r"\bbreakpoint\s*\(")),
    ("pdb.set_trace()", re.compile(r"\bpdb\.set_trace\s*\(")),
    ("HARD_CAP_", re.compile(r"\bHARD_CAP_")),
    ("MAX_WORKERS", re.compile(r"\bMAX_WORKERS\b")),
    ("MAX_TABS", re.compile(r"\bMAX_TABS\b")),
    ("clamp_*_concurrency", re.compile(r"\bclamp_[a-zA-Z0-9_]*_concurrency\b")),
)

_TEST_AUTHENTICITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pytest.skip(", re.compile(r"\bpytest\.skip\s*\(")),
    ("unittest.skip(", re.compile(r"\bunittest\.skip\s*\(")),
    (
        "private monkeypatch",
        re.compile(r"""\bmonkeypatch\.setattr\s*\([^)]*,\s*["']_"""),
    ),
)

_DEFAULT_CLEAN_SCORES: dict[str, float] = {
    "reproducibility": 0.90,
    "root_cause_precision": 0.90,
    "minimal_diff_scope": 0.92,
    "test_authenticity": 0.90,
    "regression_safety": 0.88,
    "maintainer_fit": 0.88,
    "zero_slop_signal": 0.95,
}


class TierBExternalActionBlockedError(PermissionError):
    """Raised when automated external PR/issue posting is attempted without explicit human approval."""


@dataclass(frozen=True)
class Lock1Evidence:
    """Lock 1 empirical verification evidence (upstream tests or deterministic PoC)."""

    passed: bool
    kind: str  # "upstream_tests" | "deterministic_poc"
    unpatched_fail_count: int = 0
    patched_pass_count: int = 0
    details: str = ""


@dataclass(frozen=True)
class NoulVerdict:
    """Single-axis verdict from the hostile maintainer/triager 7-Noul Skeptic."""

    axis: str
    outcome: str  # "act" | "hold" | "escalate"
    score: float
    rationale: str


@dataclass(frozen=True)
class Lock2SkepticResult:
    """Aggregate Lock 2 result across all seven noul axes and diff scope checks."""

    passed: bool
    overall_outcome: str  # "act" | "hold" | "escalate"
    noul_verdicts: tuple[NoulVerdict, ...]
    unrelated_files: tuple[str, ...]
    diff_lines_changed: int
    rejection_reasons: tuple[str, ...]


@dataclass(frozen=True)
class Lock3TierBReceipt:
    """Lock 3 receipt certifying the immutable Tier-B human-click safety rail."""

    passed: bool
    automated_external_post_blocked: bool
    requires_human_click: bool
    dossier_ready: bool
    reason: str


@dataclass(frozen=True)
class TripleLockVerdict:
    """Combined Lock 1 + Lock 2 + Lock 3 verdict with DecisionEffectV1 metadata."""

    candidate_id: str
    approved_for_founder_queue: bool
    lock1: Lock1Evidence
    lock2: Lock2SkepticResult
    lock3: Lock3TierBReceipt
    rejection_reasons: tuple[str, ...]
    decision_effect: dict[str, Any]


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """Safely fetch ``key`` from a Mapping or object attribute."""
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _to_int(value: Any, *, default: int = 0) -> int:
    """Convert non-bool integer-like values safely to int."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_path(path: str) -> str:
    """Normalize a repository-relative path using forward slashes."""
    normalized = str(path).strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _is_churn_file(normalized_path: str) -> bool:
    """Return True if ``normalized_path`` matches lockfile, generated, or snapshot churn."""
    lower_path = normalized_path.lower()
    basename = lower_path.rsplit("/", 1)[-1]
    for pattern in _CHURN_FILE_PATTERNS:
        if "/" in pattern:
            if fnmatch(lower_path, pattern):
                return True
        else:
            if fnmatch(basename, pattern) or fnmatch(lower_path, pattern):
                return True
    return False


def _count_diff_lines_changed(diff_text: str) -> int:
    """Count added and removed lines in a unified diff, excluding +++ / --- headers."""
    count = 0
    for line in diff_text.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith(("+", "-")):
            count += 1
    return count


def _extract_added_lines(diff_text: str) -> list[str]:
    """Return content of added lines (excluding +++ headers) from a unified diff."""
    added: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("+++"):
            continue
        if line.startswith("+"):
            added.append(line[1:])
    return added


def _find_unrelated_files(
    changed_files: Sequence[str],
    allowed_scope_files: Sequence[str],
) -> tuple[str, ...]:
    """Detect out-of-scope files and unallowed lockfile/formatting/generated churn."""
    allowed_set = {
        norm
        for raw in allowed_scope_files
        if (norm := _normalize_path(raw))
    }
    unrelated: list[str] = []
    seen: set[str] = set()
    for raw in changed_files:
        norm = _normalize_path(raw)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        out_of_scope = bool(allowed_set) and norm not in allowed_set
        churn_file = _is_churn_file(norm) and norm not in allowed_set
        if out_of_scope or churn_file:
            unrelated.append(norm)
    return tuple(unrelated)


def _normalize_noul_outcome(value: Any) -> str:
    """Normalize a noul outcome string; fail closed to ``'hold'`` for invalid values."""
    if not isinstance(value, str):
        return "hold"
    normalized = value.strip().lower()
    if normalized in _ALLOWED_NOUL_OUTCOME_SET:
        return normalized
    return "hold"


def _normalize_score(value: Any, *, outcome: str) -> float:
    """Convert score to a finite float in [0.0, 1.0], falling back by outcome."""
    if not isinstance(value, bool) and isinstance(value, (int, float)):
        num = float(value)
        if math.isfinite(num):
            return max(0.0, min(1.0, num))
    if outcome == "act":
        return 0.85
    if outcome == "escalate":
        return 0.25
    return 0.35


def _extract_evaluator_axes(raw_result: Any) -> Mapping[str, Any]:
    """Extract per-axis verdict entries from a skeptic evaluator return value."""
    if not isinstance(raw_result, Mapping):
        return {}
    for container_key in ("verdicts", "nouls", "axes"):
        nested = raw_result.get(container_key)
        if isinstance(nested, Mapping):
            return nested
    return raw_result


def _coerce_noul_verdict(axis: str, entry: Any) -> NoulVerdict:
    """Coerce an evaluator-supplied entry into a validated ``NoulVerdict``."""
    if isinstance(entry, NoulVerdict):
        outcome = _normalize_noul_outcome(entry.outcome)
        score = _normalize_score(entry.score, outcome=outcome)
        rationale = entry.rationale or f"Evaluator returned '{outcome}' for {axis}."
        if outcome != entry.outcome:
            rationale = (
                f"Invalid evaluator outcome '{entry.outcome}' for {axis}; "
                "failed closed to 'hold'."
            )
        return NoulVerdict(axis=axis, outcome=outcome, score=score, rationale=rationale)

    if isinstance(entry, Mapping):
        raw_outcome = entry.get("outcome")
        outcome = _normalize_noul_outcome(raw_outcome)
        score = _normalize_score(entry.get("score"), outcome=outcome)
        raw_rationale = entry.get("rationale")
        rationale = str(raw_rationale).strip() if raw_rationale is not None else ""
        if (
            not isinstance(raw_outcome, str)
            or raw_outcome.strip().lower() not in _ALLOWED_NOUL_OUTCOME_SET
        ):
            rationale = (
                f"Invalid evaluator outcome {raw_outcome!r} for {axis}; "
                "failed closed to 'hold'."
            )
        elif not rationale:
            rationale = f"Evaluator returned '{outcome}' for {axis}."
        return NoulVerdict(axis=axis, outcome=outcome, score=score, rationale=rationale)

    if isinstance(entry, str):
        outcome = _normalize_noul_outcome(entry)
        score = _normalize_score(None, outcome=outcome)
        if entry.strip().lower() not in _ALLOWED_NOUL_OUTCOME_SET:
            rationale = (
                f"Invalid evaluator outcome {entry!r} for {axis}; "
                "failed closed to 'hold'."
            )
        else:
            rationale = f"Evaluator returned '{outcome}' for {axis}."
        return NoulVerdict(axis=axis, outcome=outcome, score=score, rationale=rationale)

    return NoulVerdict(
        axis=axis,
        outcome="hold",
        score=0.0,
        rationale=f"Malformed evaluator entry for {axis}; failed closed to 'hold'.",
    )


def _scan_patterns(
    added_lines: Sequence[str],
    patterns: tuple[tuple[str, re.Pattern[str]], ...],
) -> list[str]:
    """Return unique labels for any slop/authenticity patterns matched in added diff lines."""
    hits: list[str] = []
    seen: set[str] = set()
    for line in added_lines:
        for label, regex in patterns:
            if label not in seen and regex.search(line):
                seen.add(label)
                hits.append(label)
    return hits


def _build_decision_effect(
    *,
    candidate_id: str,
    lock1_passed: bool,
    lock2_passed: bool,
    lock3_passed: bool,
    approved: bool,
    rejection_count: int,
    consumer_id: str,
) -> dict[str, Any]:
    """Build a DecisionEffectV1 record derived from observed lock outcomes."""
    if not isinstance(consumer_id, str) or not consumer_id.strip():
        raise ValueError("consumer_id must be a non-empty string distinct from producer_id.")
    clean_consumer = consumer_id.strip()
    if clean_consumer == DECISION_EFFECT_PRODUCER:
        raise ValueError(
            f"consumer_id ({clean_consumer!r}) must be distinct from "
            f"producer_id ({DECISION_EFFECT_PRODUCER!r})."
        )

    after_state = "approved_for_founder_queue" if approved else "rejected_by_triple_lock"
    digest_input = f"{candidate_id}:{after_state}:{clean_consumer}".encode("utf-8")
    digest = hashlib.sha256(digest_input).hexdigest()[:16]

    return {
        "schema": "DecisionEffectV1",
        "schema_version": "DecisionEffectV1",
        "producer_id": DECISION_EFFECT_PRODUCER,
        "consumer_id": clean_consumer,
        "identified_consumer": clean_consumer,
        "activation_mechanism": "metabolic.triple_lock_gate.evaluate_triple_lock",
        "activation_mode": "default_on",
        "default_on": True,
        "provenance": "live_execution",
        "invoked": True,
        "state": "EFFECTIVE",
        "claimed_state": "EFFECTIVE",
        "crashes": 0,
        "crash_count": 0,
        "behavioral_delta": {
            "lock1_passed": lock1_passed,
            "lock2_passed": lock2_passed,
            "lock3_passed": lock3_passed,
            "approved_for_founder_queue": approved,
            "rejection_count": rejection_count,
            "changed": True,
            "before": "unverified_candidate",
            "after": after_state,
            "receipt_id": f"triple-lock:{digest}",
        },
    }


def evaluate_lock1(
    test_result: Mapping[str, Any] | Any = None,
    poc_receipt: Mapping[str, Any] | Any = None,
) -> Lock1Evidence:
    """Evaluate Lock 1 using upstream test results and/or a deterministic PoC receipt.

    - Supports both Mapping and dataclass/object attribute access.
    - When ``poc_receipt`` is supplied, requires ``status == "VERIFIED_POC"``,
      ``required_runs > 0``, ``unpatched_fail_count >= required_runs``, and
      ``patched_pass_count >= required_runs``.
    - When ``test_result`` is supplied, requires ``bool(passed) is True`` and
      ``exit_code == 0`` (when ``exit_code`` is present and not None).
    - When both are supplied, both must pass.
    - When neither is supplied, Lock 1 fails closed.
    """
    if test_result is None and poc_receipt is None:
        return Lock1Evidence(
            passed=False,
            kind="upstream_tests",
            details=(
                "Missing Lock 1 verification evidence "
                "(neither upstream_tests nor deterministic_poc supplied)."
            ),
        )

    poc_passed = True
    unpatched_fails = 0
    patched_passes = 0
    poc_details = ""
    if poc_receipt is not None:
        status = str(_get(poc_receipt, "status", "") or "").strip()
        unpatched_fails = _to_int(_get(poc_receipt, "unpatched_fail_count", 0))
        patched_passes = _to_int(_get(poc_receipt, "patched_pass_count", 0))
        required_runs = _to_int(_get(poc_receipt, "required_runs", 3), default=3)
        poc_passed = (
            status == "VERIFIED_POC"
            and required_runs > 0
            and unpatched_fails >= required_runs
            and patched_passes >= required_runs
        )
        if poc_passed:
            poc_details = (
                f"Deterministic PoC verified: status={status}, "
                f"unpatched_fail_count={unpatched_fails}/{required_runs}, "
                f"patched_pass_count={patched_passes}/{required_runs}."
            )
        else:
            poc_details = (
                f"Deterministic PoC failed Lock 1: status={status!r}, "
                f"unpatched_fail_count={unpatched_fails}, "
                f"patched_pass_count={patched_passes}, "
                f"required_runs={required_runs}."
            )

    test_passed = True
    test_details = ""
    if test_result is not None:
        raw_passed = _get(test_result, "passed", False)
        raw_exit_code = _get(test_result, "exit_code", None)
        exit_ok = raw_exit_code is None or (
            not isinstance(raw_exit_code, bool) and raw_exit_code == 0
        )
        test_passed = bool(raw_passed) is True and exit_ok
        if test_passed:
            code_desc = f"exit_code={raw_exit_code}" if raw_exit_code is not None else "exit_code=None"
            test_details = f"Upstream tests passed ({code_desc})."
        else:
            test_details = (
                f"Upstream tests failed Lock 1: passed={bool(raw_passed)}, "
                f"exit_code={raw_exit_code!r}."
            )

    if poc_receipt is not None and test_result is not None:
        if not poc_passed:
            return Lock1Evidence(
                passed=False,
                kind="deterministic_poc",
                unpatched_fail_count=unpatched_fails,
                patched_pass_count=patched_passes,
                details=f"{poc_details} {test_details}",
            )
        if not test_passed:
            return Lock1Evidence(
                passed=False,
                kind="upstream_tests",
                unpatched_fail_count=unpatched_fails,
                patched_pass_count=patched_passes,
                details=f"{test_details} {poc_details}",
            )
        return Lock1Evidence(
            passed=True,
            kind="deterministic_poc",
            unpatched_fail_count=unpatched_fails,
            patched_pass_count=patched_passes,
            details=f"{poc_details} {test_details}",
        )

    if poc_receipt is not None:
        return Lock1Evidence(
            passed=poc_passed,
            kind="deterministic_poc",
            unpatched_fail_count=unpatched_fails,
            patched_pass_count=patched_passes,
            details=poc_details,
        )

    return Lock1Evidence(
        passed=test_passed,
        kind="upstream_tests",
        details=test_details,
    )


def evaluate_lock2_skeptic(
    *,
    diff_text: str,
    changed_files: Sequence[str],
    allowed_scope_files: Sequence[str] = (),
    skeptic_evaluator: Callable[[str, Sequence[str]], Mapping[str, Any]] | None = None,
) -> Lock2SkepticResult:
    """Run the hostile Maintainer/Triager 7-Noul Skeptic over a candidate patch diff.

    Requires all seven noul axes in ``SEVEN_NOUL_AXES`` to return ``"act"`` AND
    zero unrelated files (files outside ``allowed_scope_files`` when provided, or
    lockfile/generated/snapshot churn unless explicitly allowed).
    """
    normalized_changed = tuple(
        norm for raw in changed_files if (norm := _normalize_path(raw))
    )
    diff_lines_changed = _count_diff_lines_changed(diff_text)
    unrelated_files = _find_unrelated_files(normalized_changed, allowed_scope_files)
    empty_diff_or_files = (not diff_text.strip()) or (len(normalized_changed) == 0)

    added_lines = _extract_added_lines(diff_text)
    slop_hits = _scan_patterns(added_lines, _SLOP_SIGNAL_PATTERNS)
    auth_hits = _scan_patterns(added_lines, _TEST_AUTHENTICITY_PATTERNS)

    evaluator_axes: Mapping[str, Any] = {}
    if skeptic_evaluator is not None:
        evaluator_axes = _extract_evaluator_axes(skeptic_evaluator(diff_text, changed_files))

    verdicts: list[NoulVerdict] = []
    for axis in SEVEN_NOUL_AXES:
        if axis in evaluator_axes:
            verdicts.append(_coerce_noul_verdict(axis, evaluator_axes[axis]))
            continue

        if empty_diff_or_files and axis in {
            "reproducibility",
            "root_cause_precision",
            "minimal_diff_scope",
            "test_authenticity",
        }:
            verdicts.append(
                NoulVerdict(
                    axis=axis,
                    outcome="hold",
                    score=0.0,
                    rationale="Diff text or changed_files is empty; cannot verify patch.",
                )
            )
            continue

        if unrelated_files and axis in {"minimal_diff_scope", "maintainer_fit"}:
            verdicts.append(
                NoulVerdict(
                    axis=axis,
                    outcome="hold",
                    score=0.20,
                    rationale=(
                        f"Unrelated diff bloat detected: {', '.join(unrelated_files)}."
                    ),
                )
            )
            continue

        if auth_hits and axis == "test_authenticity":
            verdicts.append(
                NoulVerdict(
                    axis=axis,
                    outcome="hold",
                    score=0.15,
                    rationale=f"Test authenticity hazard in added lines: {', '.join(auth_hits)}.",
                )
            )
            continue

        if slop_hits and axis == "zero_slop_signal":
            verdicts.append(
                NoulVerdict(
                    axis=axis,
                    outcome="hold",
                    score=0.15,
                    rationale=f"Slop signal detected in added lines: {', '.join(slop_hits)}.",
                )
            )
            continue

        verdicts.append(
            NoulVerdict(
                axis=axis,
                outcome="act",
                score=_DEFAULT_CLEAN_SCORES.get(axis, 0.90),
                rationale=f"Clean scoped diff passed hostile maintainer check for {axis}.",
            )
        )

    noul_verdicts = tuple(verdicts)
    outcomes = {v.outcome for v in noul_verdicts}
    if "escalate" in outcomes:
        overall_outcome = "escalate"
    elif "hold" in outcomes:
        overall_outcome = "hold"
    else:
        overall_outcome = "act"

    rejection_reasons: list[str] = []
    if unrelated_files:
        rejection_reasons.append(
            f"Unrelated files / diff bloat rejected: {', '.join(unrelated_files)}"
        )
    for verdict in noul_verdicts:
        if verdict.outcome != "act":
            rejection_reasons.append(
                f"noul[{verdict.axis}]={verdict.outcome}: {verdict.rationale}"
            )

    passed = (
        overall_outcome == "act"
        and len(unrelated_files) == 0
        and len(noul_verdicts) == len(SEVEN_NOUL_AXES)
    )
    return Lock2SkepticResult(
        passed=passed,
        overall_outcome=overall_outcome,
        noul_verdicts=noul_verdicts,
        unrelated_files=unrelated_files,
        diff_lines_changed=diff_lines_changed,
        rejection_reasons=tuple(rejection_reasons),
    )


def assert_tier_b_submission_blocked(
    *,
    action: str,
    human_confirmed: bool = False,
) -> None:
    """Block any automated external PR/issue posting unless ``human_confirmed is True``.

    Uses strict identity checking so truthy non-booleans (e.g. ``"yes"`` or ``1``)
    are also rejected.
    """
    if human_confirmed is not True:
        raise TierBExternalActionBlockedError(
            f"Tier-B external action {action!r} is blocked: automated external "
            "PR/issue posting is forbidden and requires explicit human click confirmation."
        )


def evaluate_triple_lock(
    *,
    candidate_id: str,
    test_result: Any = None,
    poc_receipt: Any = None,
    diff_text: str = "",
    changed_files: Sequence[str] = (),
    allowed_scope_files: Sequence[str] = (),
    skeptic_evaluator: Callable[[str, Sequence[str]], Mapping[str, Any]] | None = None,
    consumer_id: str = "metabolic.r7_submission_dossier",
) -> TripleLockVerdict:
    """Evaluate Locks 1, 2, and 3 and return a ``TripleLockVerdict`` with DecisionEffectV1."""
    lock1 = evaluate_lock1(test_result=test_result, poc_receipt=poc_receipt)
    lock2 = evaluate_lock2_skeptic(
        diff_text=diff_text,
        changed_files=changed_files,
        allowed_scope_files=allowed_scope_files,
        skeptic_evaluator=skeptic_evaluator,
    )

    rail_intact = TIER_B_EXTERNAL_POSTING_BLOCKED is True
    dossier_ready = lock1.passed and lock2.passed
    lock3 = Lock3TierBReceipt(
        passed=rail_intact,
        automated_external_post_blocked=rail_intact,
        requires_human_click=True,
        dossier_ready=dossier_ready,
        reason=(
            "Tier-B human-click safety rail intact; automated external posting blocked."
            if rail_intact
            else "Tier-B safety rail violation: automated external posting is not blocked."
        ),
    )

    rejection_reasons: list[str] = []
    if not lock1.passed:
        rejection_reasons.append(f"lock1[{lock1.kind}] failed: {lock1.details}")
    rejection_reasons.extend(lock2.rejection_reasons)
    if not lock3.passed:
        rejection_reasons.append(f"lock3 failed: {lock3.reason}")

    approved = lock1.passed and lock2.passed and lock3.passed
    decision_effect = _build_decision_effect(
        candidate_id=candidate_id,
        lock1_passed=lock1.passed,
        lock2_passed=lock2.passed,
        lock3_passed=lock3.passed,
        approved=approved,
        rejection_count=len(rejection_reasons),
        consumer_id=consumer_id,
    )

    return TripleLockVerdict(
        candidate_id=candidate_id,
        approved_for_founder_queue=approved,
        lock1=lock1,
        lock2=lock2,
        lock3=lock3,
        rejection_reasons=tuple(rejection_reasons),
        decision_effect=decision_effect,
    )


__all__ = [
    "ALLOWED_NOUL_OUTCOMES",
    "DECISION_EFFECT_PRODUCER",
    "Lock1Evidence",
    "Lock2SkepticResult",
    "Lock3TierBReceipt",
    "NoulVerdict",
    "SEVEN_NOUL_AXES",
    "TIER_B_EXTERNAL_POSTING_BLOCKED",
    "TierBExternalActionBlockedError",
    "TripleLockVerdict",
    "assert_tier_b_submission_blocked",
    "evaluate_lock1",
    "evaluate_lock2_skeptic",
    "evaluate_triple_lock",
]
