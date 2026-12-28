"""Autonomic brownfield SessionStart bridge for ``/recover-intent``.

Connects lifecycle ``SessionStart`` events to the existing intent archaeology
harvester detector (``fractalpus.intent_archaeology.harvesters.detect_unmined_repo_intent``)
via lazy import, evaluates a Jev 1.16 3-outcome gate (``act`` / ``escalate`` /
``hold``) using canonical SSOT constants from ``fractalpus.budget.ledger``, and
pipes discovered gaps into downstream capabilities (``unhollow``,
``hunt-smartscripts``, ``reopen-ideas``, ``shatter``) with structured handoff
payloads and strictly fail-open receipts.

Note: This module lives inside the ``fractalpus.skills_mesh`` Python 3.12
namespace package. Do NOT add or require ``__init__.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Literal

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID

GateOutcome = Literal["act", "escalate", "hold"]
RepoKind = Literal["brownfield", "greenfield"]
DownstreamSkill = Literal["unhollow", "hunt-smartscripts", "reopen-ideas", "shatter"]

BRIDGE_SCHEMA_VERSION = "RecoverIntentBridgeReceiptV1"
HANDOFF_SCHEMA_VERSION = "DownstreamHandoffV1"
ENVELOPE_SCHEMA_VERSION = "IntentGapBundleV1"
REPO_SIGNAL_SCHEMA_VERSION = "RepoSignalReportV1"
JEV_GATE_SCHEMA_VERSION = "JevGateDecisionV1"

_IGNORED_DIRS: frozenset[str] = frozenset({
    ".git",
    ".ops",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "dist",
    "build",
    "target",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
})

_CODE_EXTENSIONS: frozenset[str] = frozenset({
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".rs",
    ".go",
    ".blood",
    ".gd",
    ".java",
    ".kt",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
    ".cs",
    ".rb",
    ".sh",
    ".ps1",
})

_PRIOR_ART_FILENAMES: tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "README.md",
    "plan.md",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
)

_GAP_VERDICT_ROUTING: dict[str, tuple[DownstreamSkill, ...]] = {
    "HOLLOWED_OUT": ("unhollow",),
    "STUBBED": ("unhollow",),
    "NOT_IMPLEMENTED": ("unhollow",),
    "REPEATED_FRICTION": ("hunt-smartscripts",),
    "WORKFLOW_FRICTION": ("hunt-smartscripts",),
    "TOOL_GAP": ("hunt-smartscripts",),
    "DROPPED": ("reopen-ideas",),
    "DEFERRED": ("reopen-ideas",),
    "ABANDONED": ("reopen-ideas",),
    "GRAVEYARD": ("reopen-ideas",),
    "MULTI_SUBSYSTEM": ("shatter",),
    "OVERSIZED": ("shatter",),
    "SPLIT_WAVE": ("shatter",),
    "LARGE_REFACTOR": ("shatter",),
}

_GAP_KEYWORD_ROUTING: tuple[tuple[DownstreamSkill, tuple[str, ...]], ...] = (
    ("unhollow", ("hollow", "stub", "todo", "fixme", "notimplemented", "placeholder", "unimplemented")),
    ("hunt-smartscripts", ("friction", "repeated", "manual", "automation", "smartscript", "tool_gap", "workflow")),
    ("reopen-ideas", ("dropped", "deferred", "reopen", "graveyard", "abandoned", "prior_idea", "archived")),
    ("shatter", ("multi-subsystem", "multi_subsystem", "oversized", "monolith", "god-file", "split_wave", "shatter")),
)

_DOWNSTREAM_COMMANDS: dict[str, str] = {
    "unhollow": "/unhollow",
    "hunt-smartscripts": "fractalpus hunt-smartscripts --json",
    "reopen-ideas": "fractalpus reopen-ideas --json",
    "shatter": "fractalpus shatter --json",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stable_digest(raw: str, length: int = 12) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:length]


@dataclass(frozen=True)
class RepoSignalReportV1:
    """Read-only brownfield vs greenfield classification for a repository root."""

    repo_root: str
    repo_kind: RepoKind
    brownfield_score: float
    code_file_count: int
    has_git_history: bool
    commit_count: int
    has_ops_state: bool
    has_existing_intent_audit: bool
    has_existing_gap_report: bool
    prior_art_files: tuple[str, ...] = field(default_factory=tuple)
    reasons: tuple[str, ...] = field(default_factory=tuple)
    scan_truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": REPO_SIGNAL_SCHEMA_VERSION,
            "repo_root": self.repo_root,
            "repo_kind": self.repo_kind,
            "brownfield_score": round(self.brownfield_score, 3),
            "code_file_count": self.code_file_count,
            "has_git_history": self.has_git_history,
            "commit_count": self.commit_count,
            "has_ops_state": self.has_ops_state,
            "has_existing_intent_audit": self.has_existing_intent_audit,
            "has_existing_gap_report": self.has_existing_gap_report,
            "prior_art_files": list(self.prior_art_files),
            "reasons": list(self.reasons),
            "scan_truncated": self.scan_truncated,
        }


@dataclass(frozen=True)
class JevGateDecisionV1:
    """Calibrated 3-outcome (``act`` / ``escalate`` / ``hold``) gate decision."""

    outcome: GateOutcome
    model: str
    evaluation_source: str
    jev_invoked: bool
    jev_status: str
    scores: dict[str, float] = field(default_factory=dict)
    reason: str = ""
    fallback_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": JEV_GATE_SCHEMA_VERSION,
            "outcome": self.outcome,
            "model": self.model,
            "evaluation_source": self.evaluation_source,
            "jev_invoked": self.jev_invoked,
            "jev_status": self.jev_status,
            "scores": dict(self.scores),
            "reason": self.reason,
            "fallback_reason": self.fallback_reason,
        }


@dataclass(frozen=True)
class DownstreamHandoffV1:
    """Structured handoff payload piping intent gaps into a downstream skill."""

    handoff_id: str
    target_skill: str
    source_skill: str
    envelope_schema: str
    repo_root: str
    gaps: tuple[dict[str, Any], ...]
    gap_count: int
    recommended_command: str
    status: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": HANDOFF_SCHEMA_VERSION,
            "handoff_id": self.handoff_id,
            "target_skill": self.target_skill,
            "source_skill": self.source_skill,
            "envelope_schema": self.envelope_schema,
            "repo_root": self.repo_root,
            "gaps": [dict(g) for g in self.gaps],
            "gap_count": self.gap_count,
            "recommended_command": self.recommended_command,
            "status": self.status,
            "error": self.error,
        }

    def to_envelope(self, *, root_id: str | None = None) -> dict[str, Any]:
        """Serialize this handoff as a schema-valid ``IntentGapBundleV1`` envelope."""
        from fractalpus.skills_mesh.artifact_handoff import build_envelope

        summary = (
            f"{self.source_skill} -> {self.target_skill}: "
            f"{self.gap_count} gap(s) ({self.recommended_command})"
        )
        return build_envelope(
            "IntentGapBundleV1",
            producer=self.source_skill,
            root_id=root_id or self.handoff_id,
            payload={
                "repo_root": self.repo_root,
                "intent_summary": summary,
                "gaps": [dict(g) for g in self.gaps],
                "target_skill": self.target_skill,
                "recommended_command": self.recommended_command,
                "handoff_id": self.handoff_id,
            },
        )


@dataclass(frozen=True)
class RecoverIntentBridgeReceiptV1:
    """End-to-end receipt emitted by the SessionStart ``/recover-intent`` bridge."""

    ok: bool
    event: str
    repo_root: str
    timestamp_utc: str
    should_trigger: bool
    repo_signals: RepoSignalReportV1
    intent_trigger: dict[str, Any] | None
    gate: JevGateDecisionV1
    handoffs: tuple[DownstreamHandoffV1, ...]
    errors: tuple[str, ...]
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": BRIDGE_SCHEMA_VERSION,
            "ok": self.ok,
            "event": self.event,
            "repo_root": self.repo_root,
            "timestamp_utc": self.timestamp_utc,
            "should_trigger": self.should_trigger,
            "repo_signals": self.repo_signals.to_dict(),
            "intent_trigger": self.intent_trigger,
            "gate": self.gate.to_dict(),
            "handoffs": [h.to_dict() for h in self.handoffs],
            "errors": list(self.errors),
            "elapsed_ms": round(self.elapsed_ms, 3),
        }


def _probe_git_commit_count(repo_root: Path, timeout_s: float = 1.5) -> tuple[bool, int]:
    git_marker = repo_root / ".git"
    if not git_marker.exists():
        return False, 0
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-list", "--count", "HEAD"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode == 0:
            raw = proc.stdout.strip()
            if raw.isdigit():
                return True, int(raw)
        return True, 0
    except (OSError, subprocess.SubprocessError):
        return True, 0


def detect_repo_signals(
    repo_root: str | Path,
    *,
    max_files_to_scan: int = 200,
    probe_git: bool = True,
) -> RepoSignalReportV1:
    """Classify a repository as ``brownfield`` or ``greenfield`` using fast read-only signals."""
    resolved = Path(repo_root).resolve()
    code_count = 0
    files_seen = 0
    truncated = False

    if resolved.is_dir():
        for root_dir, dirnames, filenames in os.walk(resolved):
            dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIRS]
            for fname in filenames:
                files_seen += 1
                if files_seen > max_files_to_scan:
                    truncated = True
                    break
                ext = Path(fname).suffix.lower()
                if ext in _CODE_EXTENSIONS:
                    code_count += 1
            if truncated:
                break

    prior_art: list[str] = []
    for name in _PRIOR_ART_FILENAMES:
        candidate = resolved / name
        if candidate.is_file():
            prior_art.append(name)

    has_git, commit_count = _probe_git_commit_count(resolved) if probe_git else ((resolved / ".git").exists(), 0)
    ops_dir = resolved / ".ops"
    has_ops_state = ops_dir.is_dir() and any(
        (ops_dir / marker).exists()
        for marker in ("MISSION.json", "CURRENT.md", "graveyard.jsonl", "fractalpus.json")
    )
    intent_dir = ops_dir / "intent_archaeology"
    has_existing_intent_audit = (intent_dir / "audit_report.json").is_file()
    has_existing_gap_report = (intent_dir / "INTENT_GAP_REPORT.md").is_file()

    score = 0.0
    reasons: list[str] = []
    if code_count >= 1:
        score += min(0.40, 0.15 + 0.05 * min(code_count, 5))
        reasons.append(f"code_files={code_count}")
    if has_git and commit_count >= 2:
        score += 0.30
        reasons.append(f"git_commits={commit_count}")
    elif has_git:
        score += 0.10
        reasons.append("git_initialized")
    if prior_art:
        score += min(0.20, 0.08 * len(prior_art))
        reasons.append(f"prior_art={len(prior_art)}")
    if has_ops_state:
        score += 0.15
        reasons.append("ops_state_present")
    if has_existing_intent_audit or has_existing_gap_report:
        score += 0.15
        reasons.append("intent_archaeology_artifacts_present")

    brownfield_score = min(1.0, score)
    is_brownfield = (
        brownfield_score >= 0.35
        or commit_count >= 2
        or has_existing_intent_audit
        or has_existing_gap_report
        or (code_count >= 3 and bool(prior_art))
    )
    repo_kind: RepoKind = "brownfield" if is_brownfield else "greenfield"
    if not reasons:
        reasons.append("empty_or_fresh_scaffold")

    return RepoSignalReportV1(
        repo_root=resolved.as_posix(),
        repo_kind=repo_kind,
        brownfield_score=brownfield_score,
        code_file_count=code_count,
        has_git_history=has_git,
        commit_count=commit_count,
        has_ops_state=has_ops_state,
        has_existing_intent_audit=has_existing_intent_audit,
        has_existing_gap_report=has_existing_gap_report,
        prior_art_files=tuple(prior_art),
        reasons=tuple(reasons),
        scan_truncated=truncated,
    )


def _delegate_unmined_intent_detector(
    repo_root: str | Path,
    *,
    extra_roots: Mapping[str, Any] | None = None,
    time_budget_ms: float = 20.0,
    hook_mode: bool = True,
) -> tuple[dict[str, Any] | None, str | None]:
    """Lazily delegate prompt-history detection to ``intent_archaeology.harvesters``.

    Reuses ``#3096`` directly without duplicating prompt harvesting logic.
    """
    try:
        from fractalpus.intent_archaeology.harvesters import detect_unmined_repo_intent

        trigger = detect_unmined_repo_intent(
            repo_root,
            extra_roots=extra_roots,
            time_budget_ms=time_budget_ms,
            hook_mode=hook_mode,
            use_cache=True,
            write_cache=False,
        )
        return trigger.to_dict(), None
    except Exception as exc:  # noqa: BLE001
        return None, f"intent_detector_failed_open: {exc}"


def _load_existing_gaps(repo_root: Path) -> tuple[list[dict[str, Any]], str | None]:
    """Best-effort read-only loader for existing audited intent gaps."""
    audit_path = repo_root / ".ops" / "intent_archaeology" / "audit_report.json"
    if not audit_path.is_file():
        return [], None
    try:
        data = json.loads(audit_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return [], f"audit_report_read_failed_open: {exc}"
    if not isinstance(data, Mapping):
        return [], None

    raw_items: Any = None
    for key in ("gaps", "requirements", "items", "actionable_items"):
        candidate = data.get(key)
        if isinstance(candidate, Sequence) and not isinstance(candidate, (str, bytes)):
            raw_items = candidate
            break
    if raw_items is None:
        return [], None

    gaps: list[dict[str, Any]] = []
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            continue
        verdict = str(entry.get("verdict") or entry.get("status") or "").upper()
        if verdict in {"REALIZED_LIVE", "VERIFIED", "DONE", "CLOSED", "NO_ACTION", "COMPLETE"}:
            continue
        gaps.append(dict(entry))
    return gaps, None


def _parse_jev_scores(raw: Mapping[str, Any]) -> dict[str, float]:
    candidate: Any = None
    for key in ("scores", "answers", "verdicts"):
        val = raw.get(key)
        if isinstance(val, Mapping):
            candidate = val
            break
    if not isinstance(candidate, Mapping):
        return {}
    parsed: dict[str, float] = {}
    for key, val in candidate.items():
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        fval = float(val)
        if math.isfinite(fval) and 0.0 <= fval <= 1.0:
            parsed[str(key)] = fval
    return parsed


def _deterministic_gate_fallback(
    *,
    repo_signals: RepoSignalReportV1,
    intent_trigger: Mapping[str, Any] | None,
    gap_count: int,
    jev_invoked: bool,
    jev_status: str,
    fallback_reason: str,
) -> JevGateDecisionV1:
    """Offline/error deterministic fallback for the 3-outcome Jev gate."""
    should_trigger_harvest = bool(intent_trigger and intent_trigger.get("should_trigger"))
    budget_exhausted = bool(intent_trigger and intent_trigger.get("budget_exhausted"))

    if repo_signals.repo_kind == "greenfield" and not should_trigger_harvest and gap_count == 0:
        return JevGateDecisionV1(
            outcome="hold",
            model=HOSTED_JEV_MODEL_ID,
            evaluation_source="deterministic_fallback",
            jev_invoked=jev_invoked,
            jev_status=jev_status,
            reason="greenfield_repo_no_unmined_intent_or_gaps",
            fallback_reason=fallback_reason,
        )

    if jev_invoked and jev_status in ("error", "malformed"):
        return JevGateDecisionV1(
            outcome="escalate",
            model=HOSTED_JEV_MODEL_ID,
            evaluation_source="deterministic_fallback",
            jev_invoked=jev_invoked,
            jev_status=jev_status,
            reason="jev_error_or_malformed_requires_review",
            fallback_reason=fallback_reason,
        )

    if repo_signals.repo_kind == "brownfield" and (should_trigger_harvest or gap_count > 0):
        return JevGateDecisionV1(
            outcome="act",
            model=HOSTED_JEV_MODEL_ID,
            evaluation_source="deterministic_fallback",
            jev_invoked=jev_invoked,
            jev_status=jev_status,
            reason="brownfield_repo_with_actionable_intent_signals",
            fallback_reason=fallback_reason,
        )

    if budget_exhausted and repo_signals.repo_kind == "brownfield":
        return JevGateDecisionV1(
            outcome="escalate",
            model=HOSTED_JEV_MODEL_ID,
            evaluation_source="deterministic_fallback",
            jev_invoked=jev_invoked,
            jev_status=jev_status,
            reason="brownfield_scan_budget_exhausted",
            fallback_reason=fallback_reason,
        )

    return JevGateDecisionV1(
        outcome="hold",
        model=HOSTED_JEV_MODEL_ID,
        evaluation_source="deterministic_fallback",
        jev_invoked=jev_invoked,
        jev_status=jev_status,
        reason="no_pending_unmined_intent_or_gaps",
        fallback_reason=fallback_reason,
    )


def evaluate_jev_gate(
    repo_signals: RepoSignalReportV1,
    *,
    intent_trigger: Mapping[str, Any] | None = None,
    gaps: Sequence[Mapping[str, Any]] = (),
    live_jev: bool = True,
    jev_transport: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    endpoint_url: str | None = None,
    escalate_threshold: float = 0.40,
    hold_threshold: float = 0.70,
    timeout_s: float = 5.0,
) -> JevGateDecisionV1:
    """Evaluate a Jev 1.16 3-outcome gate (``act`` / ``escalate`` / ``hold``).

    Always uses canonical ``HOSTED_JEV_MODEL_ID`` and ``HOSTED_JEV_ENDPOINT``
    from ``fractalpus.budget.ledger`` and falls back gracefully offline.
    """
    gap_count = len(gaps)
    if not live_jev:
        return _deterministic_gate_fallback(
            repo_signals=repo_signals,
            intent_trigger=intent_trigger,
            gap_count=gap_count,
            jev_invoked=False,
            jev_status="disabled",
            fallback_reason="live_jev=False",
        )

    payload: dict[str, Any] = {
        "model": HOSTED_JEV_MODEL_ID,
        "state": {
            "repo_kind": repo_signals.repo_kind,
            "brownfield_score": repo_signals.brownfield_score,
            "code_file_count": repo_signals.code_file_count,
            "commit_count": repo_signals.commit_count,
            "should_trigger_harvest": bool(intent_trigger and intent_trigger.get("should_trigger")),
            "unmined_sessions": int(intent_trigger.get("unmined_sessions_detected", 0)) if intent_trigger else 0,
            "gap_count": gap_count,
        },
        "questions": [
            {
                "id": "should_defer_or_hold",
                "question": "Should autonomic SessionStart /recover-intent hold instead of acting now?",
            },
            {
                "id": "needs_human_escalation",
                "question": "Does this brownfield intent recovery trigger require coordinator escalation?",
            },
        ],
    }

    raw: Mapping[str, Any]
    if jev_transport is not None:
        try:
            response = jev_transport(payload)
            if not isinstance(response, Mapping):
                raise ValueError(f"Expected mapping from jev_transport, got {type(response).__name__}")
            raw = response
        except Exception as exc:  # noqa: BLE001
            return _deterministic_gate_fallback(
                repo_signals=repo_signals,
                intent_trigger=intent_trigger,
                gap_count=gap_count,
                jev_invoked=True,
                jev_status="error",
                fallback_reason=str(exc),
            )
    else:
        try:
            from fractalpus.jev_adapter import ask_pack as adapter_ask_pack

            decision = adapter_ask_pack(
                payload["state"],
                payload["questions"],
                model=HOSTED_JEV_MODEL_ID,
                caller_scope="fractalpus.skills_mesh.recover_intent_bridge",
                endpoint_url=endpoint_url,
                timeout_s=timeout_s,
            )
            dec_status = str(getattr(decision, "status", "unavailable"))
            if dec_status != "ok":
                return _deterministic_gate_fallback(
                    repo_signals=repo_signals,
                    intent_trigger=intent_trigger,
                    gap_count=gap_count,
                    jev_invoked=bool(getattr(decision, "attempts", 0)),
                    jev_status="unavailable" if dec_status in {"unavailable", "skipped", "missing_api_key"} else "error",
                    fallback_reason=str(getattr(decision, "fallback_reason", None) or dec_status),
                )
            dec_answer = getattr(decision, "answer", None)
            dec_answers = getattr(decision, "answers", None)
            if dec_answers is None and isinstance(dec_answer, Mapping):
                dec_answers = dec_answer.get("answers", dec_answer)
            raw = {
                "model": getattr(decision, "answered_model", None) or HOSTED_JEV_MODEL_ID,
                "answers": dec_answers if isinstance(dec_answers, Mapping) else {},
            }
        except Exception as exc:  # noqa: BLE001
            return _deterministic_gate_fallback(
                repo_signals=repo_signals,
                intent_trigger=intent_trigger,
                gap_count=gap_count,
                jev_invoked=False,
                jev_status="unavailable",
                fallback_reason=str(exc),
            )

    answered_model = str(raw.get("model") or HOSTED_JEV_MODEL_ID)
    scores = _parse_jev_scores(raw)
    explicit_outcome = str(raw.get("outcome") or "").strip().lower()
    if explicit_outcome in ("act", "escalate", "hold"):
        outcome: GateOutcome = explicit_outcome  # type: ignore[assignment]
        return JevGateDecisionV1(
            outcome=outcome,
            model=answered_model,
            evaluation_source="hosted_jev",
            jev_invoked=True,
            jev_status="ok",
            scores=scores,
            reason=f"hosted_jev_explicit_{outcome}",
        )

    if not scores:
        return _deterministic_gate_fallback(
            repo_signals=repo_signals,
            intent_trigger=intent_trigger,
            gap_count=gap_count,
            jev_invoked=True,
            jev_status="malformed",
            fallback_reason="hosted_jev returned no valid scores or outcome",
        )

    hold_score = float(scores.get("should_defer_or_hold", 0.0))
    esc_score = float(scores.get("needs_human_escalation", 0.0))
    max_risk = max(scores.values())

    if hold_score >= hold_threshold:
        outcome = "hold"
        reason = f"hold_score={hold_score:.2f}>={hold_threshold:.2f}"
    elif esc_score >= hold_threshold or (
        escalate_threshold <= max_risk < hold_threshold
    ):
        outcome = "escalate"
        reason = f"escalation_band_score={max_risk:.2f}"
    else:
        outcome = "act"
        reason = f"low_risk_score={max_risk:.2f}<{escalate_threshold:.2f}"

    return JevGateDecisionV1(
        outcome=outcome,
        model=answered_model,
        evaluation_source="hosted_jev",
        jev_invoked=True,
        jev_status="ok",
        scores=scores,
        reason=reason,
    )


def classify_gap_targets(
    gap: Mapping[str, Any],
    *,
    verdict_routing: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str, ...]:
    """Map a single discovered gap dict to one or more downstream skill names."""
    routing = verdict_routing if verdict_routing is not None else _GAP_VERDICT_ROUTING
    targets: list[str] = []

    def _add(skill: str) -> None:
        if skill and skill not in targets:
            targets.append(skill)

    # Explicit target hints take precedence if present.
    explicit = gap.get("target_skills") or gap.get("target_skill")
    if isinstance(explicit, str) and explicit.strip():
        _add(explicit.strip())
    elif isinstance(explicit, Sequence) and not isinstance(explicit, (str, bytes)):
        for item in explicit:
            if isinstance(item, str) and item.strip():
                _add(item.strip())

    if targets:
        return tuple(targets)

    for key in ("verdict", "category", "kind", "gap_type"):
        raw_val = str(gap.get(key) or "").strip().upper()
        if raw_val in routing:
            for skill in routing[raw_val]:
                _add(skill)

    if targets:
        return tuple(targets)

    haystack = " ".join(
        str(gap.get(k) or "")
        for k in ("title", "summary", "description", "reason", "verdict", "category")
    ).lower()
    for skill, keywords in _GAP_KEYWORD_ROUTING:
        if any(kw in haystack for kw in keywords):
            _add(skill)

    # Default brownfield gap falls back to unhollow for investigation/implementation.
    if not targets:
        _add("unhollow")
    return tuple(targets)


def route_gaps_to_downstream(
    repo_root: str | Path,
    gaps: Sequence[Mapping[str, Any]],
    *,
    gate_outcome: GateOutcome = "act",
    dispatcher: Callable[[DownstreamHandoffV1], Any] | None = None,
    verdict_routing: Mapping[str, Sequence[str]] | None = None,
) -> tuple[tuple[DownstreamHandoffV1, ...], tuple[str, ...]]:
    """Group discovered gaps by downstream skill and emit structured handoff payloads.

    Strictly fail-open: individual dispatcher errors are captured on that
    handoff's ``error`` field and appended to the returned errors tuple.
    """
    resolved_root = Path(repo_root).resolve().as_posix()
    buckets: dict[str, list[dict[str, Any]]] = {}
    for idx, raw_gap in enumerate(gaps):
        if not isinstance(raw_gap, Mapping):
            continue
        gap_dict = dict(raw_gap)
        gap_dict.setdefault("gap_id", f"gap-{idx + 1}")
        for target in classify_gap_targets(gap_dict, verdict_routing=verdict_routing):
            buckets.setdefault(target, []).append(gap_dict)

    handoffs: list[DownstreamHandoffV1] = []
    errors: list[str] = []

    for target_skill in sorted(buckets.keys()):
        items = tuple(buckets[target_skill])
        digest_seed = json.dumps(
            {
                "repo_root": resolved_root,
                "target": target_skill,
                "gap_ids": [str(g.get("gap_id") or "") for g in items],
            },
            sort_keys=True,
        )
        handoff_id = f"rib-{_stable_digest(digest_seed)}"
        cmd = _DOWNSTREAM_COMMANDS.get(target_skill, f"fractalpus {target_skill} --json")

        if gate_outcome == "hold":
            handoffs.append(
                DownstreamHandoffV1(
                    handoff_id=handoff_id,
                    target_skill=target_skill,
                    source_skill="recover-intent",
                    envelope_schema=ENVELOPE_SCHEMA_VERSION,
                    repo_root=resolved_root,
                    gaps=items,
                    gap_count=len(items),
                    recommended_command=cmd,
                    status="held",
                )
            )
            continue

        if gate_outcome == "escalate":
            handoffs.append(
                DownstreamHandoffV1(
                    handoff_id=handoff_id,
                    target_skill=target_skill,
                    source_skill="recover-intent",
                    envelope_schema=ENVELOPE_SCHEMA_VERSION,
                    repo_root=resolved_root,
                    gaps=items,
                    gap_count=len(items),
                    recommended_command=cmd,
                    status="escalate_pending",
                )
            )
            continue

        draft = DownstreamHandoffV1(
            handoff_id=handoff_id,
            target_skill=target_skill,
            source_skill="recover-intent",
            envelope_schema=ENVELOPE_SCHEMA_VERSION,
            repo_root=resolved_root,
            gaps=items,
            gap_count=len(items),
            recommended_command=cmd,
            status="queued" if dispatcher is None else "dispatched",
        )

        if dispatcher is not None:
            try:
                dispatcher(draft)
            except Exception as exc:  # noqa: BLE001
                err_msg = f"handoff_dispatch_failed_open[{target_skill}]: {exc}"
                errors.append(err_msg)
                draft = DownstreamHandoffV1(
                    handoff_id=draft.handoff_id,
                    target_skill=draft.target_skill,
                    source_skill=draft.source_skill,
                    envelope_schema=draft.envelope_schema,
                    repo_root=draft.repo_root,
                    gaps=draft.gaps,
                    gap_count=draft.gap_count,
                    recommended_command=draft.recommended_command,
                    status="failed_open",
                    error=err_msg,
                )

        handoffs.append(draft)

    return tuple(handoffs), tuple(errors)


def run_session_start_recover_intent_bridge(
    repo_root: str | Path,
    *,
    gaps: Sequence[Mapping[str, Any]] | None = None,
    extra_roots: Mapping[str, Any] | None = None,
    time_budget_ms: float = 20.0,
    hook_mode: bool = True,
    probe_git: bool = True,
    live_jev: bool = True,
    jev_transport: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    dispatcher: Callable[[DownstreamHandoffV1], Any] | None = None,
    verdict_routing: Mapping[str, Sequence[str]] | None = None,
) -> RecoverIntentBridgeReceiptV1:
    """Autonomic ``SessionStart`` entry point for the ``/recover-intent`` bridge.

    Always fail-open: returns a structured ``RecoverIntentBridgeReceiptV1``
    without raising on missing API keys, offline networks, detector errors, or
    downstream dispatcher failures.
    """
    t0 = time.perf_counter()
    resolved_root = Path(repo_root).resolve()
    errors: list[str] = []

    signals = detect_repo_signals(resolved_root, probe_git=probe_git)

    intent_trigger: dict[str, Any] | None = None
    if signals.repo_kind == "brownfield" or extra_roots is not None:
        intent_trigger, detect_err = _delegate_unmined_intent_detector(
            resolved_root,
            extra_roots=extra_roots,
            time_budget_ms=time_budget_ms,
            hook_mode=hook_mode,
        )
        if detect_err:
            errors.append(detect_err)

    effective_gaps: list[dict[str, Any]]
    if gaps is not None:
        effective_gaps = [dict(g) for g in gaps if isinstance(g, Mapping)]
    else:
        loaded_gaps, load_err = _load_existing_gaps(resolved_root)
        effective_gaps = loaded_gaps
        if load_err:
            errors.append(load_err)

    gate = evaluate_jev_gate(
        signals,
        intent_trigger=intent_trigger,
        gaps=effective_gaps,
        live_jev=live_jev,
        jev_transport=jev_transport,
    )

    handoffs, dispatch_errors = route_gaps_to_downstream(
        resolved_root,
        effective_gaps,
        gate_outcome=gate.outcome,
        dispatcher=dispatcher,
        verdict_routing=verdict_routing,
    )
    errors.extend(dispatch_errors)

    should_trigger = (
        signals.repo_kind == "brownfield"
        and gate.outcome == "act"
        and (
            bool(intent_trigger and intent_trigger.get("should_trigger"))
            or bool(effective_gaps)
        )
    )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return RecoverIntentBridgeReceiptV1(
        ok=True,
        event="SessionStart",
        repo_root=resolved_root.as_posix(),
        timestamp_utc=_utc_now_iso(),
        should_trigger=should_trigger,
        repo_signals=signals,
        intent_trigger=intent_trigger,
        gate=gate,
        handoffs=handoffs,
        errors=tuple(errors),
        elapsed_ms=elapsed_ms,
    )
