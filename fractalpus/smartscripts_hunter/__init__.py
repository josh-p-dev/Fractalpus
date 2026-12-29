"""Gen-3 Consent-First SmartScript Hunter, v2.1 DAG Compiler, Graduation Ratchet & 3-Tier Airlock."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.smartscripts_hunter.airgap import (
    DEFAULT_EXCLUDE_PATTERNS,
    ensure_git_info_exclude,
    is_within_repo,
    redact_user_home,
    safe_write_json,
    scrub_secrets,
    scrub_structure,
)
from fractalpus.smartscripts_hunter.airlock import promote_smartscript
from fractalpus.smartscripts_hunter.compiler import (
    CompiledSmartScriptArtifact,
    compile_cluster_to_dag,
    compose_workflow_dag,
    execute_compiled_artifact,
)
from fractalpus.smartscripts_hunter.consent import (
    VALID_MODES,
    VALID_SCOPES,
    get_consent_status,
    require_consent,
    revoke_consent,
    set_consent,
)
from fractalpus.smartscripts_hunter.graduation import (
    check_blood_s0_leaf_eligibility,
    graduate_smartscript,
    record_live_outcome,
    rollback_smartscript,
)
from fractalpus.smartscripts_hunter.scanner import (
    DEFAULT_BUDGET_MS,
    DEFAULT_MAX_BYTES_PER_FILE,
    DEFAULT_MAX_LINES_PER_FILE,
    HuntScanReport,
    WorkflowCluster,
    _read_tail_lines,
    scan_repo,
)


def synthesize_from_scan(
    report: Any,
    repo_root_legacy: Any = None,
    *,
    repo_root: Path | str | None = None,
    min_count: int = 2,
    auto_graduate: bool = True,
    auto_promote_tier2: bool = False,
    tier2_dir: Path | str | None = None,
    export_upstream_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Compile recurring clusters from a ``HuntScanReport`` into real DAG artifacts.

    Accepts canonical ``synthesize_from_scan(report, repo_root=...)`` and gracefully
    tolerates legacy positional ``synthesize_from_scan(repo_root, report, ...)`` calls.
    """
    actual_report = report
    actual_root: Path | str | None = repo_root

    # Backcompat: legacy callers pass (repo_root, report) positionally.
    if isinstance(report, (Path, str)) and repo_root_legacy is not None:
        actual_root = report
        actual_report = repo_root_legacy
    elif actual_root is None and isinstance(repo_root_legacy, (Path, str)):
        actual_root = repo_root_legacy

    if actual_root is None:
        raw_root = getattr(actual_report, "repo_root", None)
        if raw_root:
            actual_root = raw_root
        else:
            raise ValueError("synthesize_from_scan requires repo_root")

    root = Path(actual_root).resolve()
    ensure_git_info_exclude(root)
    clusters = getattr(actual_report, "clusters", None) or []
    results: list[dict[str, Any]] = []

    for cluster in clusters:
        freq = int(
            cluster.get("frequency", 0)
            if isinstance(cluster, Mapping)
            else getattr(cluster, "frequency", 0)
        )
        if freq < int(min_count):
            continue

        pattern_key = str(
            cluster.get("pattern_key", "workflow")
            if isinstance(cluster, Mapping)
            else getattr(cluster, "pattern_key", "workflow")
        )
        sample_cmds = (
            cluster.get("sample_commands", ())
            if isinstance(cluster, Mapping)
            else getattr(cluster, "sample_commands", ())
        )
        steps = list(sample_cmds) if sample_cmds else [pattern_key.replace("-", " ")]
        cluster_payload = {
            "cluster_id": pattern_key,
            "name": pattern_key,
            "description": f"Synthesized SmartScript for recurring workflow '{pattern_key}'",
            "steps": steps,
            "occurrences": freq,
            "universal_eligible": bool(
                cluster.get("reusable_upstream", False)
                if isinstance(cluster, Mapping)
                else getattr(cluster, "reusable_upstream", False)
            ),
        }

        artifact = compile_cluster_to_dag(cluster_payload, repo_root=root)
        grad_receipt: dict[str, Any] | None = None
        if auto_graduate:
            grad_receipt = graduate_smartscript(artifact, repo_root=root)

        tier2_receipt: dict[str, Any] | None = None
        if auto_promote_tier2 and artifact.universal_eligible and grad_receipt and grad_receipt.get("ok"):
            tier2_receipt = promote_smartscript(
                artifact.pack_id,
                target_tier=2,
                repo_root=root,
                tier2_dir=tier2_dir,
            )

        if export_upstream_dir is not None:
            exp_root = Path(export_upstream_dir).resolve()
            safe_write_json(
                exp_root / f"{artifact.pack_id}.json",
                artifact.to_dict(),
                repo_root=None,
                scrub=True,
            )

        results.append(
            {
                "pack_id": artifact.pack_id,
                "name": artifact.name,
                "pattern_key": pattern_key,
                "frequency": freq,
                "artifact": artifact.to_dict(),
                "graduated": bool(grad_receipt and grad_receipt.get("ok")),
                "graduation_receipt": grad_receipt,
                "tier2_promotion": tier2_receipt,
            }
        )

    return results


def run_hunt_cycle(
    repo_root: Path | str,
    *,
    scope: str | None = None,
    dry_run: bool = False,
    budget_ms: int = DEFAULT_BUDGET_MS,
    auto_graduate: bool = True,
    auto_promote_tier2: bool = False,
    interactive: bool = False,
    global_consent_path: Path | None = None,
    tier2_dir: Path | str | None = None,
    extra_roots: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Run one consent-gated Gen-3 SmartScript hunt, compile, and graduation cycle."""
    root = Path(repo_root).resolve()

    if scope is None:
        consent = require_consent(
            root,
            interactive=interactive,
            global_path=global_consent_path,
        )
        if not consent["granted"]:
            return {
                "organ": "smartscripts_hunter",
                "status": "ok",
                "repo_root": str(root),
                "dry_run": bool(dry_run),
                "consent_granted": False,
                "consent_status": consent["status"],
                "consent_source": consent["source"],
                "needs_prompt": True,
                "prompt_options": consent["prompt_options"],
                "scanned": False,
                "clusters": [],
                "graduated": [],
            }
        effective_scope = consent["effective_scope"]
        consent_status = consent["status"]
        consent_source = consent["source"]
    else:
        if scope not in VALID_SCOPES:
            raise ValueError(f"Invalid scope {scope!r}. Expected one of: {VALID_SCOPES}")
        effective_scope = scope
        consent_status = "explicit_override"
        consent_source = "caller"

    report = scan_repo(
        root,
        scope=effective_scope,
        budget_ms=budget_ms,
        extra_roots=extra_roots,
        write_report=not dry_run,
        global_consent_path=global_consent_path,
    )

    synthesized: list[dict[str, Any]] = []
    if not dry_run and report.clusters:
        synthesized = synthesize_from_scan(
            report,
            repo_root=root,
            auto_graduate=auto_graduate,
            auto_promote_tier2=auto_promote_tier2,
            tier2_dir=tier2_dir,
        )

    graduated_ids = [item["pack_id"] for item in synthesized if item.get("graduated")]
    return {
        "organ": "smartscripts_hunter",
        "status": "ok",
        "repo_root": str(root),
        "dry_run": bool(dry_run),
        "consent_granted": True,
        "consent_status": consent_status,
        "consent_source": consent_source,
        "consent_scope": effective_scope,
        "needs_prompt": False,
        "scanned": True,
        "elapsed_ms": report.elapsed_ms,
        "budget_ms": report.budget_ms,
        "budget_exceeded": report.budget_exceeded,
        "files_scanned": report.files_scanned,
        "files_truncated": report.files_truncated,
        "files_skipped_budget": report.files_skipped_budget,
        "events_extracted": report.events_extracted,
        "secrets_redacted": report.secrets_redacted,
        "clusters": [c.to_dict() for c in report.clusters],
        "motifs": list(report.motifs),
        "synthesized": synthesized,
        "graduated": graduated_ids,
    }


hunt = run_hunt_cycle


# ---------------------------------------------------------------------------
# Lightweight backcompat adapters for un-migrated callers (hunt_smartscripts_cmd.py)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolEvent:
    """Lightweight event record adapter for legacy ``evaluate_window`` callers."""

    tool: str
    action: str = ""
    pattern_key: str = ""
    inputs: dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0
    llm_tokens_est: int = 0
    parallel_group: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ToolEvent:
        return cls(
            tool=str(raw.get("tool", "")),
            action=str(raw.get("action", "")),
            pattern_key=str(raw.get("pattern_key", "")),
            inputs=dict(raw.get("inputs") or {}),
            duration_ms=float(raw.get("duration_ms", 0.0)),
            llm_tokens_est=int(raw.get("llm_tokens_est", 0)),
            parallel_group=str(raw.get("parallel_group", "")),
        )


@dataclass
class _WindowDecision:
    action: str
    gate_outcome: str
    pattern_key: str
    match_count: int
    matched_tool_id: str | None = None
    composed: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "gate_outcome": self.gate_outcome,
            "pattern_key": self.pattern_key,
            "match_count": self.match_count,
            "matched_tool_id": self.matched_tool_id,
            "composed": self.composed,
        }


def evaluate_window(
    events: Sequence[ToolEvent],
    *,
    repo_root: Path | str,
    min_pattern_count: int = 2,
    auto_register: bool = True,
) -> _WindowDecision:
    """Evaluate a window of ``ToolEvent`` records via Gen-3 ``compose_workflow_dag``."""
    counts: dict[str, int] = {}
    samples: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        key = ev.pattern_key or f"{ev.tool}-{ev.action}".strip("-") or "workflow"
        counts[key] = counts.get(key, 0) + 1
        samples.setdefault(key, []).append(
            {
                "id": f"step_{len(samples.get(key, [])) + 1}",
                "kind": "det",
                "action": f"{ev.tool}_{ev.action}".strip("_") or key,
            }
        )

    if not counts:
        return _WindowDecision(
            action="noop",
            gate_outcome="skip",
            pattern_key="",
            match_count=0,
        )

    best_key, best_count = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
    if best_count < int(min_pattern_count):
        return _WindowDecision(
            action="observe",
            gate_outcome="skip",
            pattern_key=best_key,
            match_count=best_count,
        )

    composed = compose_workflow_dag(
        best_key,
        samples[best_key],
        repo_root=repo_root,
        graduate=bool(auto_register),
    )
    return _WindowDecision(
        action="compose_now",
        gate_outcome="act" if composed.get("ok") else "block",
        pattern_key=best_key,
        match_count=best_count,
        matched_tool_id=composed.get("pack_id"),
        composed=composed,
    )


# ---------------------------------------------------------------------------
# Lazy __getattr__ forwarding for legacy jev_tuner symbols
# ---------------------------------------------------------------------------

_JEV_TUNER_EXPORTS = frozenset(
    {
        "LabeledOutcome",
        "PerturbationCase",
        "calibrate_threshold",
        "check_choice_permutation_stability",
        "check_perturbation_sensitivity",
        "tune_node",
        "rollback_node",
    }
)


@dataclass(frozen=True)
class _FallbackLabeledOutcome:
    node_id: str = "default"
    case_id: str = ""
    predicted_prob: float = 0.5
    actual_label: bool = False
    prevented_failure: bool = False
    state_digest: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> _FallbackLabeledOutcome:
        return cls(
            node_id=str(raw.get("node_id", "default")),
            case_id=str(raw.get("case_id", "")),
            predicted_prob=float(raw.get("predicted_prob", 0.5)),
            actual_label=bool(raw.get("actual_label", False)),
            prevented_failure=bool(raw.get("prevented_failure", False)),
            state_digest=str(raw.get("state_digest", "")),
            metadata=dict(raw.get("metadata") or {}),
        )


@dataclass(frozen=True)
class _FallbackPerturbationCase:
    case_id: str
    variant: str
    state: dict[str, Any]
    expected_behavior: str = ""


def _fallback_check_perturbation_sensitivity(
    node_def: Mapping[str, Any],
    evaluator: Callable[..., Any] | None = None,
    cases: Sequence[Any] | None = None,
) -> dict[str, Any]:
    if evaluator is None:
        return {"sensitive": False, "ok": False, "reason": "evaluator_missing_fail_closed"}
    test_cases = list(cases or ())
    if not test_cases:
        return {"sensitive": False, "ok": False, "reason": "cases_missing_fail_closed"}
    observed: set[str] = set()
    for case in test_cases:
        state = getattr(case, "state", case)
        out = evaluator(node_def, state)
        observed.add(str(out))
    sensitive = len(observed) >= 2
    return {
        "sensitive": sensitive,
        "ok": sensitive,
        "reason": "perturbation_sensitive" if sensitive else "non_perturbing_cosmetic_node",
    }


def _fallback_choice_perm_stability(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {"applicable": False, "stable": True, "permutations_generated": 0}


def _fallback_calibrate_threshold(
    outcomes: Sequence[Any],
    *,
    current_threshold: float = 0.72,
) -> dict[str, Any]:
    return {
        "improved": False,
        "recommended_threshold": current_threshold,
        "sample_count": len(outcomes),
    }


def _fallback_tune_node(
    node_def: Mapping[str, Any],
    outcomes: Sequence[Any],
    *,
    repo_root: Path | str,
    promote: bool = True,
    **_kwargs: Any,
) -> dict[str, Any]:
    _ = (repo_root, promote)
    return {
        "node_id": str(node_def.get("id", "jev_s1_gate")),
        "promoted": False,
        "lint_ok": False,
        "perturbation": {"sensitive": False, "reason": "tuner_module_not_installed"},
        "sample_count": len(outcomes),
    }


def _fallback_rollback_node(node_id: str, repo_root: Path | str) -> dict[str, Any]:
    return rollback_smartscript(node_id, repo_root=repo_root)


_JEV_TUNER_FALLBACKS: dict[str, Any] = {
    "LabeledOutcome": _FallbackLabeledOutcome,
    "PerturbationCase": _FallbackPerturbationCase,
    "calibrate_threshold": _fallback_calibrate_threshold,
    "check_choice_permutation_stability": _fallback_choice_perm_stability,
    "check_perturbation_sensitivity": _fallback_check_perturbation_sensitivity,
    "tune_node": _fallback_tune_node,
    "rollback_node": _fallback_rollback_node,
}


def __getattr__(name: str) -> Any:
    if name in _JEV_TUNER_EXPORTS:
        try:
            from fractalpus.jev_cells import tuner as _jev_tuner  # type: ignore[import-not-found]

            return getattr(_jev_tuner, name)
        except (ImportError, AttributeError):
            return _JEV_TUNER_FALLBACKS[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "CompiledSmartScriptArtifact",
    "DEFAULT_BUDGET_MS",
    "DEFAULT_EXCLUDE_PATTERNS",
    "DEFAULT_MAX_BYTES_PER_FILE",
    "DEFAULT_MAX_LINES_PER_FILE",
    "HuntScanReport",
    "ToolEvent",
    "VALID_MODES",
    "VALID_SCOPES",
    "WorkflowCluster",
    "_read_tail_lines",
    "check_blood_s0_leaf_eligibility",
    "compile_cluster_to_dag",
    "compose_workflow_dag",
    "ensure_git_info_exclude",
    "evaluate_window",
    "execute_compiled_artifact",
    "get_consent_status",
    "graduate_smartscript",
    "hunt",
    "is_within_repo",
    "promote_smartscript",
    "record_live_outcome",
    "redact_user_home",
    "require_consent",
    "revoke_consent",
    "rollback_smartscript",
    "run_hunt_cycle",
    "safe_write_json",
    "scan_repo",
    "scrub_secrets",
    "scrub_structure",
    "set_consent",
    "synthesize_from_scan",
]
