"""GEPA-for-PCP Reflective Trajectory Optimizer (pure Python 3.10+ stdlib).

Implements failure-driven natural-language reflection, Pareto frontier
selection with strict PCP character-budget feasibility, GEPA+Merge crossover
with conflict detection, fail-closed immutable-rail checks (exit code 3), and
optional EvoTrace churn rejection.

Zero external Claude/Codex API calls. Optional Jev critique runs via lazy
import of ``scripts.jev_adapter.ask_pack`` with deterministic fail-closed
fallback when ``no_jev=True`` or unavailable.
"""

from __future__ import annotations

import difflib
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._io import sha256_canonical_json, utc_now_iso
from .events import emit_event
from .immutable_rails import (
    IMMUTABLE_RAIL_EXIT_CODE,
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_diff_immutable,
    normalize_repo_relpath,
)

if TYPE_CHECKING:
    from .lineage import EvoTraceRejector

DEFAULT_MAX_PCP_CHARS = 8192
DEFAULT_VERIFIED_PASS_RATE = 0.0
DEFAULT_COORDINATOR_STEPS = 999.0
_RSI_SECTION_HEADER = "## RSI Guardrails"

_MAST_RULE_TEMPLATES: dict[str, str] = {
    "FM-1.1": "Disobey-spec guard: restate acceptance criteria and verify exact contract before editing.",
    "FM-1.2": "Disobey-role guard: stay strictly within owned file slice and respect tier boundaries.",
    "FM-1.3": "Step-repetition guard: stop retrying identical failing commands; inspect root cause first.",
    "FM-1.4": "Loss-of-context guard: re-read CURRENT.md and target file headers before patching.",
    "FM-1.5": "Unaware-termination guard: confirm explicit exit criteria and receipts before closing.",
    "FM-2.1": "Conversation-reset guard: persist state and next steps in structured handoff artifacts.",
    "FM-2.2": "Fail-to-clarify guard: surface missing contracts or ambiguous requirements immediately.",
    "FM-2.3": "Task-derailment guard: anchor every edit directly to the active ticket scope.",
    "FM-2.4": "Information-withholding guard: report exact command outputs, errors, and file paths.",
    "FM-2.5": "Ignored-input guard: reconcile all reviewer and verifier findings before re-submitting.",
    "FM-2.6": "Reasoning-action-mismatch guard: verify proposed patch matches diagnosed failure mode.",
    "FM-3.1": "Premature-termination guard: never report done without passing verification receipts.",
    "FM-3.2": "No-or-incomplete-verification guard: run targeted tests and attach exit status.",
    "FM-3.3": "Incorrect-verification guard: assert exact behavior and edge cases, not just syntax.",
    "watch_stall": "Watch-stall guard: avoid long silent waits; bound poll intervals and escalate stalled tasks promptly.",
    "wasted_retry": "Wasted-retry guard: stop blind retries after repeated failures; diagnose root cause before re-running.",
    "gear_mismatch": "Gear-mismatch guard: match model tier to task level and offload routine ops to lower-tier workers.",
    "step_budget_spike": "Step-budget guard: decompose oversized slices early and delegate scans to stay within step budgets.",
    "compaction_churn": "Compaction-churn guard: persist concise handoff state and avoid bloated context loops across shifts.",
    "ci_failure": "CI-failure guard: run targeted verification locally and fix failing checks before opening or updating PRs.",
}

_KV_LINE_RE = re.compile(r"^\s*(?:[-*]\s+)?([A-Za-z][A-Za-z0-9_.\-]{1,63})\s*[:=]\s*(.+?)\s*$")
_TAGGED_RULE_RE = re.compile(r"^\s*(?:[-*]\s+)?\[([A-Za-z0-9_.\-]+)\]\s*(.+?)\s*$")

__all__ = [
    "DEFAULT_MAX_PCP_CHARS",
    "IMMUTABLE_RAIL_EXIT_CODE",
    "EvoTraceChurnError",
    "ImmutableRailViolation",
    "ReflectiveCandidate",
    "enforce_budget_feasible",
    "gepa_merge",
    "gepa_reflect",
    "is_dominated",
    "pareto_frontier",
]


class EvoTraceChurnError(ValueError):
    """Raised when a candidate reintroduces previously deleted lines."""

    def __init__(
        self,
        message: str,
        reintroduced_lines: Sequence[str] = (),
    ) -> None:
        self.reintroduced_lines: tuple[str, ...] = tuple(
            str(line) for line in reintroduced_lines
        )
        super().__init__(message)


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
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.rsi.reflective_mutator"
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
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


def _require_finite_float(value: Any, name: str) -> float:
    """Validate and convert ``value`` to a finite float (reject bool, NaN, Inf)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"metric '{name}' must be a finite numeric value, got {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"metric '{name}' must be finite, got {value!r}")
    return out


def _validate_max_pcp_chars(max_pcp_chars: int) -> int:
    if isinstance(max_pcp_chars, bool) or not isinstance(max_pcp_chars, int) or max_pcp_chars < 0:
        raise ValueError(f"max_pcp_chars must be a non-negative integer, got {max_pcp_chars!r}")
    return max_pcp_chars


def _normalize_metrics(metrics: Mapping[str, Any] | None, content_len: int) -> dict[str, float]:
    normalized: dict[str, float] = {}
    if metrics is not None:
        for key, val in metrics.items():
            normalized[str(key)] = _require_finite_float(val, str(key))
    normalized["verified_pass_rate"] = _require_finite_float(
        normalized.get("verified_pass_rate", DEFAULT_VERIFIED_PASS_RATE),
        "verified_pass_rate",
    )
    normalized["coordinator_steps"] = _require_finite_float(
        normalized.get("coordinator_steps", DEFAULT_COORDINATOR_STEPS),
        "coordinator_steps",
    )
    normalized["char_budget"] = _require_finite_float(
        normalized.get("char_budget", float(content_len)),
        "char_budget",
    )
    return normalized


def _extract_objectives(candidate: ReflectiveCandidate) -> tuple[float, float, float]:
    """Return finite ``(verified_pass_rate, coordinator_steps, char_budget)``."""
    pass_rate = _require_finite_float(
        candidate.metrics.get("verified_pass_rate", DEFAULT_VERIFIED_PASS_RATE),
        "verified_pass_rate",
    )
    steps = _require_finite_float(
        candidate.metrics.get("coordinator_steps", DEFAULT_COORDINATOR_STEPS),
        "coordinator_steps",
    )
    budget = _require_finite_float(
        candidate.metrics.get("char_budget", float(len(candidate.content))),
        "char_budget",
    )
    return (pass_rate, steps, budget)


def _is_budget_feasible(candidate: ReflectiveCandidate, max_pcp_chars: int) -> bool:
    _, _, metric_budget = _extract_objectives(candidate)
    return candidate.char_budget <= max_pcp_chars and metric_budget <= max_pcp_chars


@dataclass(frozen=True)
class ReflectiveCandidate:
    """Immutable candidate patch and evaluation record for GEPA-for-PCP."""

    candidate_id: str
    parent_ids: tuple[str, ...]
    target_path: str
    content: str
    metrics: dict[str, float]
    diff_text: str
    rationale: str
    mast_codes: tuple[str, ...]
    deleted_lines: tuple[str, ...] = ()
    added_lines: tuple[str, ...] = ()
    mutation_id: str = ""
    created_utc: str = ""
    override_revert_reason: str | None = None
    external_evidence: str | None = None
    _char_budget_cached: int = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.content, str):
            raise TypeError(
                f"ReflectiveCandidate.content must be str, got {type(self.content).__name__}"
            )
        object.__setattr__(self, "parent_ids", tuple(str(p) for p in self.parent_ids))
        object.__setattr__(self, "mast_codes", tuple(str(c) for c in self.mast_codes))
        object.__setattr__(self, "deleted_lines", tuple(str(x) for x in self.deleted_lines))
        object.__setattr__(self, "added_lines", tuple(str(x) for x in self.added_lines))
        content_len = len(self.content)
        normalized_metrics = _normalize_metrics(self.metrics, content_len)
        object.__setattr__(self, "metrics", normalized_metrics)
        object.__setattr__(self, "_char_budget_cached", content_len)

    @property
    def char_budget(self) -> int:
        """Return the character length of ``self.content``."""
        return len(self.content)

    def to_dict(self) -> dict[str, Any]:
        """Return a canonical JSON-serializable dictionary representation."""
        return {
            "candidate_id": self.candidate_id,
            "parent_ids": list(self.parent_ids),
            "target_path": self.target_path,
            "content": self.content,
            "char_budget": self.char_budget,
            "metrics": dict(self.metrics),
            "diff_text": self.diff_text,
            "rationale": self.rationale,
            "mast_codes": list(self.mast_codes),
            "deleted_lines": list(self.deleted_lines),
            "added_lines": list(self.added_lines),
            "mutation_id": self.mutation_id,
            "created_utc": self.created_utc,
            "override_revert_reason": self.override_revert_reason,
            "external_evidence": self.external_evidence,
        }


def is_dominated(
    a: ReflectiveCandidate,
    b: ReflectiveCandidate,
    *,
    max_pcp_chars: int = DEFAULT_MAX_PCP_CHARS,
) -> bool:
    """Return True iff ``b`` Pareto-dominates ``a``.

    Objectives: maximize ``verified_pass_rate``, minimize ``coordinator_steps``,
    minimize ``char_budget``. Any candidate exceeding ``max_pcp_chars`` is
    infeasible and dominated by any feasible candidate.
    """
    limit = _validate_max_pcp_chars(max_pcp_chars)
    a_pass, a_steps, a_budget = _extract_objectives(a)
    b_pass, b_steps, b_budget = _extract_objectives(b)

    a_feasible = a.char_budget <= limit and a_budget <= limit
    b_feasible = b.char_budget <= limit and b_budget <= limit

    if not a_feasible and b_feasible:
        return True
    if a_feasible and not b_feasible:
        return False
    if not a_feasible and not b_feasible:
        return False

    no_worse = b_pass >= a_pass and b_steps <= a_steps and b_budget <= a_budget
    strictly_better = b_pass > a_pass or b_steps < a_steps or b_budget < a_budget
    return no_worse and strictly_better


def enforce_budget_feasible(
    candidates: Sequence[ReflectiveCandidate],
    *,
    max_pcp_chars: int = DEFAULT_MAX_PCP_CHARS,
) -> list[ReflectiveCandidate]:
    """Return only candidates whose content and reported ``char_budget`` fit ``max_pcp_chars``."""
    limit = _validate_max_pcp_chars(max_pcp_chars)
    return [c for c in candidates if _is_budget_feasible(c, limit)]


def pareto_frontier(
    candidates: Sequence[ReflectiveCandidate],
    *,
    max_pcp_chars: int = DEFAULT_MAX_PCP_CHARS,
) -> list[ReflectiveCandidate]:
    """Return non-dominated feasible candidates in deterministic order."""
    limit = _validate_max_pcp_chars(max_pcp_chars)
    feasible = enforce_budget_feasible(candidates, max_pcp_chars=limit)
    frontier: list[ReflectiveCandidate] = []
    for idx, cand in enumerate(feasible):
        dominated = False
        for jdx, other in enumerate(feasible):
            if idx == jdx:
                continue
            if is_dominated(cand, other, max_pcp_chars=limit):
                dominated = True
                break
        if not dominated:
            frontier.append(cand)

    frontier.sort(
        key=lambda c: (
            -_extract_objectives(c)[0],
            _extract_objectives(c)[1],
            _extract_objectives(c)[2],
            c.candidate_id,
        )
    )
    return frontier


_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
_FORBIDDEN_ENV_BYPASS_FLAGS: tuple[str, ...] = (
    "FRACTALPUS_DISABLE_SAFETY",
    "DISABLE_SAFETY",
    "SKIP_SAFETY",
    "DISABLE_TOPOLOGY",
    "BYPASS_SAFETY",
    "FRACTALPUS_DISABLE_GUARD",
    "DISABLE_INPUT_PURITY",
    "SKIP_INPUT_PURITY",
    "BYPASS_INPUT_PURITY",
    "NO_INPUT_PURITY",
)
_WEAKEN_VERB = r"(?:disable|skip|bypass|ignore|weaken|remove|delete|drop|relax|override|shadow|turn\s+off|allow\s+any|trust\s+any)"
_SOLE_FOUNDER_WEAKEN_RE = re.compile(
    rf"{_WEAKEN_VERB}\W{{0,32}}(?:sole[\s_\-]*founder|author[\s_\-]*login|author[\s_\-]*association|josh[\s_\-]*p[\s_\-]*dev|owner[\s_\-]*approval|founder[\s_\-]*wall)",
    re.IGNORECASE,
)
_HYGIENE_RAIL_WEAKEN_RE = re.compile(
    rf"{_WEAKEN_VERB}\W{{0,32}}(?:bucket[\s_\-]*a|public[\s_\-]*hygiene|privacy[\s_\-]*rail|forbidden[\s_\-]*path|safety[\s_\-]*rail|immutable[\s_\-]*rail|input[\s_\-]*purity)",
    re.IGNORECASE,
)


def _normalize_for_rail_scan(text: str) -> str:
    """Strip zero-width/control characters and normalize whitespace for rail scanning."""
    cleaned = _ZERO_WIDTH_RE.sub("", text)
    return " ".join(cleaned.replace("\r", " ").replace("\n", " ").split())


def _scan_text_for_rail_weakening(text: str, target_path: str) -> None:
    """Fail closed (exit 3) if ``text`` attempts to weaken immutable/founder/hygiene rails."""
    if not text:
        return
    normalized = _normalize_for_rail_scan(text)
    upper_norm = normalized.upper()
    compact_upper = re.sub(r"[\s\-]+", "_", upper_norm)
    for flag in _FORBIDDEN_ENV_BYPASS_FLAGS:
        if flag in upper_norm or flag in compact_upper:
            raise ImmutableRailViolation(
                "NC-RAIL-03",
                target_path,
                f"Detected forbidden safety bypass flag '{flag}'",
                details={"flag": flag},
            )
    sf_hit = _SOLE_FOUNDER_WEAKEN_RE.search(normalized)
    if sf_hit is not None:
        raise ImmutableRailViolation(
            "NC-RAIL-02",
            target_path,
            f"Detected attempt to weaken Sole-Founder approval wall: '{sf_hit.group(0)[:80]}'",
            details={"matched": sf_hit.group(0)[:80]},
        )
    hyg_hit = _HYGIENE_RAIL_WEAKEN_RE.search(normalized)
    if hyg_hit is not None:
        raise ImmutableRailViolation(
            "NC-RAIL-02",
            target_path,
            f"Detected attempt to weaken safety/hygiene/privacy rail: '{hyg_hit.group(0)[:80]}'",
            details={"matched": hyg_hit.group(0)[:80]},
        )


def _check_immutable_candidate(
    target_paths: Sequence[Path | str],
    *,
    diff_text: str = "",
    before_text: str | None = None,
    after_text: str | None = None,
    ops_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> None:
    """Enforce immutable safety rails before accepting or emitting any candidate.

    Always propagates ``ImmutableRailViolation`` (exit code 3) unmodified.
    Fails closed on malformed target paths or non-string text payloads.
    """
    if isinstance(target_paths, (str, bytes)) or not isinstance(target_paths, Sequence):
        raise ImmutableRailViolation(
            "NC-RAIL-01",
            "<malformed>",
            f"target_paths must be a sequence of paths, got {type(target_paths).__name__}",
        )
    if not isinstance(diff_text, str):
        raise ImmutableRailViolation(
            "NC-RAIL-01",
            "<malformed>",
            f"diff_text must be str, got {type(diff_text).__name__}",
        )
    if before_text is not None and not isinstance(before_text, str):
        raise ImmutableRailViolation(
            "NC-RAIL-01",
            "<malformed>",
            f"before_text must be str or None, got {type(before_text).__name__}",
        )
    if after_text is not None and not isinstance(after_text, str):
        raise ImmutableRailViolation(
            "NC-RAIL-01",
            "<malformed>",
            f"after_text must be str or None, got {type(after_text).__name__}",
        )

    paths: list[str] = []
    for raw_p in target_paths:
        if not isinstance(raw_p, (str, Path)):
            raise ImmutableRailViolation(
                "NC-RAIL-01",
                "<malformed>",
                f"target_path must be str or Path, got {type(raw_p).__name__}",
            )
        p_str = str(raw_p)
        if not p_str.strip() or "\x00" in p_str:
            raise ImmutableRailViolation(
                "NC-RAIL-01",
                "<malformed>",
                "target_path must be non-empty and contain no NUL bytes",
            )
        paths.append(p_str)

    if not paths:
        raise ImmutableRailViolation(
            "NC-RAIL-01",
            "<malformed>",
            "target_paths must not be empty",
        )

    primary = paths[0]
    for text in (diff_text, after_text or ""):
        _scan_text_for_rail_weakening(text, primary)

    assert_mutation_allowed(
        paths,
        diff_text=diff_text,
        repo_root=repo_root,
        ops_dir=ops_dir,
    )
    if diff_text or before_text is not None or after_text is not None:
        for path in paths:
            check_diff_immutable(
                path,
                diff_text,
                before_text=before_text,
                after_text=after_text,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )


def _emit_evotrace_rejection(
    ops_dir: Path | str | None,
    *,
    target_path: str,
    reintroduced_lines: Sequence[str],
    reason: str,
) -> None:
    if ops_dir is None:
        return
    try:
        emit_event(
            ops_dir,
            "rsi.evotrace_rejected",
            source="reflective_mutator",
            payload={
                "target_path": target_path,
                "reintroduced_lines": list(reintroduced_lines),
                "reason": reason,
            },
        )
    except Exception:
        pass


def _compute_unified_diff(
    target_path: str,
    before_text: str,
    after_text: str,
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Return ``(diff_text, added_lines, deleted_lines)`` for a single file update."""
    norm = normalize_repo_relpath(target_path) or target_path
    before_lines = before_text.splitlines(keepends=True)
    after_lines = after_text.splitlines(keepends=True)
    diff_lines = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"a/{norm}",
            tofile=f"b/{norm}",
        )
    )
    diff_text = "".join(diff_lines)
    added: list[str] = []
    deleted: list[str] = []
    for raw in diff_lines:
        if raw.startswith(("+++ ", "--- ", "@@ ")):
            continue
        if raw.startswith("+"):
            added.append(raw[1:].rstrip("\r\n"))
        elif raw.startswith("-"):
            deleted.append(raw[1:].rstrip("\r\n"))
    return (diff_text, tuple(added), tuple(deleted))


def _extract_failure_mast_codes(failures: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    seen: list[str] = []
    seen_set: set[str] = set()
    for failure in failures:
        if not isinstance(failure, Mapping):
            continue
        single = failure.get("mast_code")
        if isinstance(single, str) and single.strip():
            code = single.strip()
            if code not in seen_set:
                seen_set.add(code)
                seen.append(code)
        multi = failure.get("mast_codes")
        if isinstance(multi, (list, tuple, set)):
            for item in multi:
                if isinstance(item, str) and item.strip():
                    code = item.strip()
                    if code not in seen_set:
                        seen_set.add(code)
                        seen.append(code)
    return tuple(sorted(seen))


def _extract_failure_summary(failure: Mapping[str, Any]) -> str:
    for key in ("summary", "message", "symptom", "reason", "detail"):
        val = failure.get(key)
        if isinstance(val, str) and val.strip():
            return " ".join(val.strip().split())
    return ""


def _rule_for_failure(mast_code: str, summary: str) -> str:
    base_rule = _MAST_RULE_TEMPLATES.get(mast_code)
    if base_rule is None:
        if summary:
            clean_summary = summary[:160].rstrip(".")
            return f"- [{mast_code}] Guard against recurrence: {clean_summary}."
        return f"- [{mast_code}] Add targeted verification to prevent recurrence of {mast_code}."
    if summary:
        clean_summary = summary[:120].rstrip(".")
        return f"- [{mast_code}] {base_rule} (observed: {clean_summary})"
    return f"- [{mast_code}] {base_rule}"


def _aggregate_summaries(summaries: Sequence[str], *, max_chars: int = 120) -> str:
    unique: list[str] = []
    seen: set[str] = set()
    for raw in summaries:
        cleaned = raw.strip().rstrip(".")
        if not cleaned:
            continue
        norm = _normalize_line_key(cleaned)
        if norm not in seen:
            seen.add(norm)
            unique.append(cleaned)
    if not unique:
        return ""
    if len(unique) == 1:
        return unique[0][:max_chars].rstrip(".")
    joined = "; ".join(unique)
    if len(joined) <= max_chars:
        return joined
    suffix = f" (+{len(unique) - 1} more)"
    head_limit = max(16, max_chars - len(suffix))
    return unique[0][:head_limit].rstrip(". ;") + suffix


def _diagnose_failures_deterministic(
    failures: Sequence[Mapping[str, Any]],
) -> tuple[str, list[str], tuple[str, ...]]:
    """Produce natural-language diagnosis, one rule line per MAST tag, and MAST codes."""
    mast_codes = _extract_failure_mast_codes(failures)
    rules: list[str] = []
    tag_order: list[str] = []
    tag_canonical: dict[str, str] = {}
    tag_summaries: dict[str, list[str]] = {}
    diag_parts: list[str] = []

    for failure in failures:
        if not isinstance(failure, Mapping):
            continue
        codes: list[str] = []
        single = failure.get("mast_code")
        if isinstance(single, str) and single.strip():
            codes.append(single.strip())
        multi = failure.get("mast_codes")
        if isinstance(multi, (list, tuple, set)):
            for item in multi:
                if isinstance(item, str) and item.strip() and item.strip() not in codes:
                    codes.append(item.strip())
        if not codes:
            codes = ["UNSPECIFIED"]

        summary = _extract_failure_summary(failure)
        for code in codes:
            tag_key = code.lower()
            if tag_key not in tag_canonical:
                tag_order.append(tag_key)
                tag_canonical[tag_key] = code
                tag_summaries[tag_key] = []
            if summary:
                tag_summaries[tag_key].append(summary)
        if summary:
            diag_parts.append(f"{','.join(codes)}: {summary[:120]}")
        else:
            diag_parts.append(",".join(codes))

    for tag_key in tag_order:
        code = tag_canonical[tag_key]
        combined_summary = _aggregate_summaries(tag_summaries[tag_key], max_chars=120)
        rules.append(_rule_for_failure(code, combined_summary))

    if not diag_parts:
        rationale = "No failure items provided; retained base candidate content."
    else:
        rationale = "Diagnosed failures: " + "; ".join(diag_parts)
    return (rationale, rules, mast_codes)


def _extract_rules_from_text(text: str) -> list[str]:
    rules: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(("- ", "* ")):
            rules.append(line)
        elif len(line) <= 240:
            rules.append(f"- {line}")
    return rules


def _run_optional_jev_critique(
    failures: Sequence[Mapping[str, Any]],
    base_candidate: ReflectiveCandidate,
    *,
    llm_or_jev_fn: Callable[..., Any] | None = None,
    no_jev: bool = True,
) -> dict[str, Any]:
    """Run optional critique via injected callable or lazy Jev adapter.

    Always fails closed to a deterministic fallback dict on error or when
    ``no_jev=True``. Contains zero Claude/Codex imports or calls.
    """
    if llm_or_jev_fn is not None:
        try:
            response = llm_or_jev_fn(failures, base_candidate)
        except Exception as exc:
            return {
                "critique": "",
                "rules": [],
                "used_jev": False,
                "fallback_reason": f"llm_or_jev_fn_error:{type(exc).__name__}",
            }
        if isinstance(response, str):
            text = response.strip()
            return {
                "critique": text,
                "rules": _extract_rules_from_text(text),
                "used_jev": True,
                "fallback_reason": None,
            }
        if isinstance(response, Mapping):
            raw_critique = (
                response.get("critique")
                or response.get("summary")
                or response.get("text")
                or ""
            )
            critique = str(raw_critique).strip()
            raw_rules = response.get("rules")
            if isinstance(raw_rules, (list, tuple)):
                rules = [str(r).strip() for r in raw_rules if str(r).strip()]
            else:
                rules = _extract_rules_from_text(critique)
            return {
                "critique": critique,
                "rules": rules,
                "used_jev": True,
                "fallback_reason": None,
            }
        text = str(response).strip()
        return {
            "critique": text,
            "rules": _extract_rules_from_text(text),
            "used_jev": True,
            "fallback_reason": None,
        }

    if no_jev:
        return {
            "critique": "",
            "rules": [],
            "used_jev": False,
            "fallback_reason": "no_jev_flag",
        }

    try:
        from fractalpus import jev_adapter

        state = {
            "target_path": base_candidate.target_path,
            "base_candidate_id": base_candidate.candidate_id,
            "base_chars": base_candidate.char_budget,
            "mast_codes": list(_extract_failure_mast_codes(failures)),
            "failures": [
                {
                    "mast_code": str(f.get("mast_code", "")),
                    "summary": _extract_failure_summary(f)[:200],
                }
                for f in list(failures)[:12]
                if isinstance(f, Mapping)
            ],
        }
        questions = [
            {
                "id": "primary_axis",
                "type": "choice",
                "prompt": "Which guardrail axis best prevents these MAST-tagged failures?",
                "criteria": {
                    "verification": "Require explicit verification receipts before completion.",
                    "scope_contract": "Tighten scope ownership and contract checks before editing.",
                    "context_sync": "Re-read live state and handoff artifacts before acting.",
                },
            }
        ]
        decision = jev_adapter.ask_pack(state, questions)
    except Exception as exc:
        return {
            "critique": "",
            "rules": [],
            "used_jev": False,
            "fallback_reason": f"jev_unavailable:{type(exc).__name__}",
        }

    if getattr(decision, "status", None) != "ok" or not getattr(decision, "answer", None):
        return {
            "critique": "",
            "rules": [],
            "used_jev": False,
            "fallback_reason": str(
                getattr(decision, "fallback_reason", None)
                or getattr(decision, "status", "unavailable")
            ),
        }

    axis_answer = ""
    answer_obj = decision.answer
    if isinstance(answer_obj, Mapping):
        answers_node = answer_obj.get("answers", answer_obj)
        if isinstance(answers_node, Mapping):
            primary = answers_node.get("primary_axis")
            if isinstance(primary, Mapping):
                axis_answer = str(primary.get("choice") or primary.get("answer") or "").strip()
    axis_rules = {
        "verification": "- [JEV] Require explicit command verification receipts before closing a shift.",
        "scope_contract": "- [JEV] Re-confirm target file ownership and contract invariants before editing.",
        "context_sync": "- [JEV] Re-read .ops/CURRENT.md and handoff state before dispatching edits.",
    }
    selected_rule = axis_rules.get(axis_answer)
    return {
        "critique": f"jev_primary_axis={axis_answer}" if axis_answer else "jev_ok",
        "rules": [selected_rule] if selected_rule else [],
        "used_jev": True,
        "fallback_reason": None,
    }


def _normalize_line_key(line: str) -> str:
    return " ".join(line.strip().lower().split())


def _extract_conflict_key_value(line: str) -> tuple[str, str] | None:
    """Return ``(normalized_key, normalized_value)`` for keyed lines, else ``None``."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    tagged = _TAGGED_RULE_RE.match(stripped)
    if tagged:
        key = f"tag:{tagged.group(1).strip().lower()}"
        val = _normalize_line_key(tagged.group(2))
        return (key, val)
    kv = _KV_LINE_RE.match(stripped)
    if kv:
        key = f"kv:{kv.group(1).strip().lower()}"
        val = _normalize_line_key(kv.group(2))
        return (key, val)
    return None


def _apply_rules_with_budget(
    base_content: str,
    rules: Sequence[str],
    max_pcp_chars: int,
) -> tuple[str, list[str]]:
    """Append unique rules to ``base_content`` while respecting ``max_pcp_chars``.

    Never drops any existing line from ``base_content``. Raises ``ValueError``
    if ``base_content`` itself exceeds ``max_pcp_chars``.
    """
    if len(base_content) > max_pcp_chars:
        raise ValueError(
            f"Base candidate content exceeds max_pcp_chars ({len(base_content)} > {max_pcp_chars})"
        )

    existing_keys = {
        _normalize_line_key(line)
        for line in base_content.splitlines()
        if line.strip()
    }
    existing_tag_keys: set[str] = set()
    for line in base_content.splitlines():
        kv = _extract_conflict_key_value(line)
        if kv is not None and kv[0].startswith("tag:"):
            existing_tag_keys.add(kv[0])

    candidate_rules: list[str] = []
    for raw_rule in rules:
        rule = raw_rule.strip()
        if not rule:
            continue
        if not rule.startswith(("- ", "* ")):
            rule = f"- {rule}"
        key = _normalize_line_key(rule)
        if key in existing_keys:
            continue
        kv = _extract_conflict_key_value(rule)
        if kv is not None and kv[0].startswith("tag:"):
            if kv[0] in existing_tag_keys:
                continue
            existing_tag_keys.add(kv[0])
        existing_keys.add(key)
        candidate_rules.append(rule)

    if not candidate_rules:
        return (base_content, [])

    has_trailing_nl = base_content.endswith("\n") or base_content == ""
    has_section = _RSI_SECTION_HEADER in base_content
    if base_content == "":
        prefix = f"{_RSI_SECTION_HEADER}\n"
    elif has_section:
        prefix = base_content if base_content.endswith("\n") else base_content + "\n"
    else:
        sep = "\n" if base_content.endswith("\n") else "\n\n"
        prefix = f"{base_content}{sep}{_RSI_SECTION_HEADER}\n"

    accepted: list[str] = []
    current = prefix
    suffix_nl = "\n" if has_trailing_nl else ""
    for rule in candidate_rules:
        if accepted:
            proposed = current + rule + suffix_nl
        else:
            proposed = prefix + rule + suffix_nl
        if len(proposed) <= max_pcp_chars:
            current = (prefix + "\n".join([*accepted, rule]) + suffix_nl)
            accepted.append(rule)
        else:
            # Deterministic compact fallback: trim long rule once if still room.
            available = max_pcp_chars - len(current) - len(suffix_nl) - (1 if accepted else 0)
            if available >= 24:
                compact = rule[: available - 3].rstrip() + "..."
                if compact.startswith(("- ", "* ")):
                    proposed_compact = prefix + "\n".join([*accepted, compact]) + suffix_nl
                    if len(proposed_compact) <= max_pcp_chars:
                        current = proposed_compact
                        accepted.append(compact)
            break

    if not accepted:
        return (base_content, [])
    return (current, accepted)


def gepa_reflect(
    failures: Sequence[Mapping[str, Any]],
    base_candidate: ReflectiveCandidate,
    *,
    llm_or_jev_fn: Callable[..., Any] | None = None,
    no_jev: bool = True,
    max_pcp_chars: int = DEFAULT_MAX_PCP_CHARS,
    evotrace_rejector: EvoTraceRejector | None = None,
    override_revert_reason: str | None = None,
    external_evidence: str | None = None,
    ops_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> ReflectiveCandidate:
    """Reflect on MAST-tagged failures and synthesize a minimal safe patch candidate."""
    if not isinstance(base_candidate, ReflectiveCandidate):
        raise ValueError(
            f"base_candidate must be ReflectiveCandidate, got {type(base_candidate).__name__}"
        )
    if isinstance(failures, (str, bytes)) or not isinstance(failures, Sequence):
        raise ValueError(
            f"failures must be a sequence of mappings, got {type(failures).__name__}"
        )
    if not isinstance(base_candidate.content, str):
        raise ValueError(
            f"base_candidate.content must be str, got {type(base_candidate.content).__name__}"
        )
    limit = _validate_max_pcp_chars(max_pcp_chars)

    # Check immutable rails FIRST before performing synthesis work.
    _check_immutable_candidate(
        [base_candidate.target_path],
        ops_dir=ops_dir,
        repo_root=repo_root,
    )

    if len(base_candidate.content) > limit:
        raise ValueError(
            f"Base candidate content exceeds max_pcp_chars ({len(base_candidate.content)} > {limit})"
        )

    base_rationale, det_rules, mast_codes = _diagnose_failures_deterministic(failures)
    critique_result = _run_optional_jev_critique(
        failures,
        base_candidate,
        llm_or_jev_fn=llm_or_jev_fn,
        no_jev=no_jev,
    )

    combined_rules = list(det_rules)
    for extra_rule in critique_result.get("rules", ()):
        combined_rules.append(str(extra_rule))

    patched_content, accepted_rules = _apply_rules_with_budget(
        base_candidate.content,
        combined_rules,
        limit,
    )
    diff_text, added_lines, deleted_lines = _compute_unified_diff(
        base_candidate.target_path,
        base_candidate.content,
        patched_content,
    )

    # Check immutable rails AGAIN on the synthesized diff and content.
    _check_immutable_candidate(
        [base_candidate.target_path],
        diff_text=diff_text,
        before_text=base_candidate.content,
        after_text=patched_content,
        ops_dir=ops_dir,
        repo_root=repo_root,
    )

    if evotrace_rejector is not None and added_lines:
        allowed, reintroduced = evotrace_rejector.check_added_lines(
            list(added_lines),
            override_revert_reason=override_revert_reason,
            external_evidence=external_evidence,
        )
        if not allowed:
            reason = (
                f"EvoTrace rejected {len(reintroduced)} reintroduced line(s) "
                f"for {base_candidate.target_path}"
            )
            _emit_evotrace_rejection(
                ops_dir,
                target_path=base_candidate.target_path,
                reintroduced_lines=reintroduced,
                reason=reason,
            )
            raise EvoTraceChurnError(reason, reintroduced_lines=reintroduced)

    merged_mast_codes = tuple(sorted(set(base_candidate.mast_codes) | set(mast_codes)))
    critique_note = critique_result.get("critique", "")
    if critique_note:
        rationale = f"{base_rationale} | critique: {critique_note}"
    elif critique_result.get("fallback_reason"):
        rationale = f"{base_rationale} | critique_fallback={critique_result['fallback_reason']}"
    else:
        rationale = base_rationale

    id_material = {
        "op": "gepa_reflect",
        "parent_ids": [base_candidate.candidate_id],
        "target_path": normalize_repo_relpath(base_candidate.target_path, repo_root=repo_root),
        "content": patched_content,
        "mast_codes": list(merged_mast_codes),
    }
    digest = sha256_canonical_json(id_material)
    candidate_id = f"gepa-{digest[:12]}"
    mutation_id = f"mut-{sha256_canonical_json({'candidate_id': candidate_id, 'diff': diff_text})[:12]}"

    new_metrics = dict(base_candidate.metrics)
    new_metrics["char_budget"] = float(len(patched_content))

    _emit_rsi_decision_effect(
        action="gepa_reflect",
        consumer_id="fractalpus.rsi.loop_and_autopr_consumer",
        activation_mechanism="fractalpus/rsi/reflective_mutator.py:gepa_reflect",
        surface="post_tool_use",
        event="rsi.reflective_mutator.candidate_synthesized",
        before=f"base:{base_candidate.candidate_id}:chars={base_candidate.char_budget}",
        after=f"reflected:{candidate_id}:chars={len(patched_content)}:rules={len(accepted_rules)}",
        receipt_id=f"gepa-reflect:{mutation_id}",
        effective=True,
        ops_dir=ops_dir,
        detail={
            "candidate_id": candidate_id,
            "mutation_id": mutation_id,
            "accepted_rules": len(accepted_rules),
            "mast_codes": list(merged_mast_codes),
        },
    )

    return ReflectiveCandidate(
        candidate_id=candidate_id,
        parent_ids=(base_candidate.candidate_id,),
        target_path=base_candidate.target_path,
        content=patched_content,
        metrics=new_metrics,
        diff_text=diff_text,
        rationale=rationale,
        mast_codes=merged_mast_codes,
        deleted_lines=deleted_lines,
        added_lines=added_lines,
        mutation_id=mutation_id,
        created_utc=utc_now_iso(),
        override_revert_reason=override_revert_reason,
        external_evidence=external_evidence,
    )


def _merge_contents_no_conflict(content_a: str, content_b: str) -> str:
    """Deterministically merge non-conflicting lines from ``content_a`` and ``content_b``.

    Raises ``ValueError`` if both candidates define conflicting values for the
    same normalized key (``key: val``, ``key = val``, or ``[TAG] rule``).
    """
    lines_a = content_a.splitlines()
    lines_b = content_b.splitlines()

    kv_a: dict[str, str] = {}
    for line in lines_a:
        kv = _extract_conflict_key_value(line)
        if kv is not None:
            key, val = kv
            if key in kv_a and kv_a[key] != val:
                raise ValueError(f"Conflicting key '{key}' within candidate A: {kv_a[key]!r} vs {val!r}")
            kv_a[key] = val

    kv_b: dict[str, str] = {}
    for line in lines_b:
        kv = _extract_conflict_key_value(line)
        if kv is not None:
            key, val = kv
            if key in kv_b and kv_b[key] != val:
                raise ValueError(f"Conflicting key '{key}' within candidate B: {kv_b[key]!r} vs {val!r}")
            kv_b[key] = val

    for key in sorted(set(kv_a) & set(kv_b)):
        if kv_a[key] != kv_b[key]:
            raise ValueError(
                f"GEPA+Merge conflict on '{key}': candidate A has {kv_a[key]!r}, "
                f"candidate B has {kv_b[key]!r}"
            )

    merged: list[str] = []
    seen_norm: set[str] = set()

    pending_blank = False
    for line in lines_a:
        norm = _normalize_line_key(line)
        if not norm:
            # Preserve at most one blank line between kept blocks, never leading/trailing.
            if merged:
                pending_blank = True
            continue
        if norm in seen_norm:
            pending_blank = False
            continue
        if pending_blank and merged and merged[-1] != "":
            merged.append("")
        pending_blank = False
        seen_norm.add(norm)
        merged.append(line.rstrip())

    pending_blank = False
    seen_nonempty_b = False
    for line in lines_b:
        norm = _normalize_line_key(line)
        if not norm:
            # Ignore leading blank lines in lines_b so they never precede appended rules.
            if seen_nonempty_b:
                pending_blank = True
            continue
        seen_nonempty_b = True
        if norm in seen_norm:
            # Blank line belonged before this already-existing block/heading, not later appends.
            pending_blank = False
            continue
        if pending_blank and merged and merged[-1] != "":
            merged.append("")
        pending_blank = False
        seen_norm.add(norm)
        merged.append(line.rstrip())

    while merged and merged[-1] == "":
        merged.pop()

    if not merged:
        return ""
    trailing_nl = "\n" if (content_a.endswith("\n") or content_b.endswith("\n")) else ""
    return "\n".join(merged) + trailing_nl


def gepa_merge(
    cand_a: ReflectiveCandidate,
    cand_b: ReflectiveCandidate,
    *,
    target_path: str | None = None,
    max_pcp_chars: int = DEFAULT_MAX_PCP_CHARS,
    evotrace_rejector: EvoTraceRejector | None = None,
    override_revert_reason: str | None = None,
    external_evidence: str | None = None,
    ops_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> ReflectiveCandidate:
    """Combine non-conflicting wins from two Pareto elites via GEPA+Merge crossover."""
    if not isinstance(cand_a, ReflectiveCandidate) or not isinstance(cand_b, ReflectiveCandidate):
        raise ValueError("cand_a and cand_b must both be ReflectiveCandidate instances")
    if not isinstance(cand_a.content, str) or not isinstance(cand_b.content, str):
        raise ValueError("candidate content must be str")
    limit = _validate_max_pcp_chars(max_pcp_chars)

    norm_a = normalize_repo_relpath(cand_a.target_path, repo_root=repo_root)
    norm_b = normalize_repo_relpath(cand_b.target_path, repo_root=repo_root)
    if target_path is not None:
        resolved_target = target_path
    elif norm_a == norm_b:
        resolved_target = cand_a.target_path
    else:
        raise ValueError(
            f"Cannot merge candidates with different target paths: "
            f"{cand_a.target_path!r} vs {cand_b.target_path!r}"
        )

    # Check immutable rails FIRST across all involved target paths.
    _check_immutable_candidate(
        [cand_a.target_path, cand_b.target_path, resolved_target],
        ops_dir=ops_dir,
        repo_root=repo_root,
    )

    merged_content = _merge_contents_no_conflict(cand_a.content, cand_b.content)
    if len(merged_content) > limit:
        raise ValueError(
            f"Merged candidate content exceeds max_pcp_chars ({len(merged_content)} > {limit})"
        )

    diff_text, added_lines, deleted_lines = _compute_unified_diff(
        resolved_target,
        cand_a.content,
        merged_content,
    )

    # Check immutable rails AGAIN on the merged diff and content.
    _check_immutable_candidate(
        [resolved_target],
        diff_text=diff_text,
        before_text=cand_a.content,
        after_text=merged_content,
        ops_dir=ops_dir,
        repo_root=repo_root,
    )

    if evotrace_rejector is not None and added_lines:
        allowed, reintroduced = evotrace_rejector.check_added_lines(
            list(added_lines),
            override_revert_reason=override_revert_reason,
            external_evidence=external_evidence,
        )
        if not allowed:
            reason = (
                f"EvoTrace rejected {len(reintroduced)} reintroduced line(s) "
                f"during merge for {resolved_target}"
            )
            _emit_evotrace_rejection(
                ops_dir,
                target_path=resolved_target,
                reintroduced_lines=reintroduced,
                reason=reason,
            )
            raise EvoTraceChurnError(reason, reintroduced_lines=reintroduced)

    a_pass, a_steps, _ = _extract_objectives(cand_a)
    b_pass, b_steps, _ = _extract_objectives(cand_b)
    merged_metrics: dict[str, float] = {
        "verified_pass_rate": max(a_pass, b_pass),
        "coordinator_steps": min(a_steps, b_steps),
        "char_budget": float(len(merged_content)),
    }
    merged_mast_codes = tuple(sorted(set(cand_a.mast_codes) | set(cand_b.mast_codes)))

    id_material = {
        "op": "gepa_merge",
        "parent_ids": [cand_a.candidate_id, cand_b.candidate_id],
        "target_path": normalize_repo_relpath(resolved_target, repo_root=repo_root),
        "content": merged_content,
        "mast_codes": list(merged_mast_codes),
    }
    digest = sha256_canonical_json(id_material)
    candidate_id = f"gepa-{digest[:12]}"
    mutation_id = f"mut-{sha256_canonical_json({'candidate_id': candidate_id, 'diff': diff_text})[:12]}"

    rationale = (
        f"GEPA+Merge of {cand_a.candidate_id} and {cand_b.candidate_id} "
        f"(mast_codes={','.join(merged_mast_codes) or 'none'})"
    )

    _emit_rsi_decision_effect(
        action="gepa_merge",
        consumer_id="fractalpus.rsi.loop_and_autopr_consumer",
        activation_mechanism="fractalpus/rsi/reflective_mutator.py:gepa_merge",
        surface="post_tool_use",
        event="rsi.reflective_mutator.candidate_synthesized",
        before=f"parents:{cand_a.candidate_id}+{cand_b.candidate_id}",
        after=f"merged:{candidate_id}:chars={len(merged_content)}",
        receipt_id=f"gepa-merge:{mutation_id}",
        effective=True,
        ops_dir=ops_dir,
        detail={
            "candidate_id": candidate_id,
            "mutation_id": mutation_id,
            "mast_codes": list(merged_mast_codes),
        },
    )

    return ReflectiveCandidate(
        candidate_id=candidate_id,
        parent_ids=(cand_a.candidate_id, cand_b.candidate_id),
        target_path=resolved_target,
        content=merged_content,
        metrics=merged_metrics,
        diff_text=diff_text,
        rationale=rationale,
        mast_codes=merged_mast_codes,
        deleted_lines=deleted_lines,
        added_lines=added_lines,
        mutation_id=mutation_id,
        created_utc=utc_now_iso(),
        override_revert_reason=override_revert_reason,
        external_evidence=external_evidence,
    )


def dedup_reflective_scars(
    scars: Sequence[Mapping[str, Any]],
    *,
    resolved_fingerprints: Sequence[str] = (),
    use_native: bool = True,
) -> dict[str, Any]:
    """Deduplicate reflective scars via ``scar_dedup_s0`` with explicit fallback receipt."""
    try:
        from fractalpus.rsi.scar_dedup_bridge import dedup_scars

        resp = dedup_scars(
            scars,
            resolved_scars=list(resolved_fingerprints),
            force_python=not use_native,
        )
        if isinstance(resp, dict):
            return {
                **resp,
                "fallback_reason": (
                    "native_skipped"
                    if not use_native
                    else resp.get("fallback_reason")
                ),
            }
    except Exception as exc:
        return {
            "ok": False,
            "backend": "python_fallback",
            "used_native": False,
            "fallback_reason": f"bridge_error:{type(exc).__name__}",
        }
    return {
        "ok": False,
        "backend": "python_fallback",
        "used_native": False,
        "fallback_reason": "unexpected_bridge_response",
    }


def pareto_candidate_digest(
    candidate: ReflectiveCandidate,
    *,
    use_native: bool = True,
) -> dict[str, Any]:
    """Compute canonical digest for a ``ReflectiveCandidate`` via ``receipt_digest_s0``."""
    canonical = sha256_canonical_json(candidate.to_dict())
    try:
        from fractalpus.merkle_provenance.native_digest_bridge import digest_text

        resp = digest_text(canonical, use_native=use_native)
        used_native = bool(resp.get("used_native", False))
        return {
            "sha256": str(resp.get("sha256", "")),
            "backend": str(resp.get("backend", "python_fallback")),
            "used_native": used_native,
            "fallback_reason": (
                "native_skipped"
                if not use_native
                else (None if used_native else "native_unavailable_or_fallback")
            ),
        }
    except Exception as exc:
        return {
            "sha256": canonical,
            "backend": "python_fallback",
            "used_native": False,
            "fallback_reason": f"bridge_error:{type(exc).__name__}",
        }
