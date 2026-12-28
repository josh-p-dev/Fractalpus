"""Axis-C Polyglot Downstream Crucible for all 12 autonomic capabilities (#3503 / Epic #3492).

Exercises the real ``fractalpus.skills_mesh`` runtime end-to-end against clean,
non-Fractalpus synthetic git repositories in Python, TypeScript, and Rust:

- Dynamic ``SKILL.md`` discovery and atomic ``.ops/skills_mesh_index.json`` generation
  (``manifest_indexer``) with zero hardcoded skill registries.
- Autonomous dispatch across all 8 lifecycle boundaries (``SessionStart``,
  ``PreInvocation``, ``PreToolUse``, ``PostToolUse``, ``Stop``, ``bus``, ``wave``,
  ``autopilot``) covering all 12 autonomic capabilities without slash commands.
- Jev 3-outcome gating (``act`` / ``escalate`` / ``hold``) and fail-open handler
  isolation (``autonomic_dispatcher``).
- Causal cycle breaking (``A -> B -> A``), re-entrant dispatch cycle suppression,
  priority ordering, and semantic-delta deduplication (``reflex_arbitrator``).
- Typed cross-organ envelope propagation across all 8 built-in schemas plus
  fail-closed rejection of malformed or tampered envelopes (``artifact_handoff``).
- Hybrid S0 + Jev tie-breaking routing, follow-up chains, and feedback logging
  (``skill_router``).
- Brownfield ``SessionStart`` intent recovery bridge across polyglot repos
  (``recover_intent_bridge``).
- Dynamic Auto-Composer portal projection and edge discovery (``skill_portals``).
- Clean tracked git working tree invariant in every synthetic polyglot repo.

SSOT Scar Law: ``HOSTED_JEV_MODEL_ID`` is imported from ``fractalpus.budget.ledger``;
no model slug or endpoint URL literals are duplicated here.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.skills_mesh import (
    artifact_handoff,
    autonomic_dispatcher,
    manifest_indexer,
    recover_intent_bridge,
    reflex_arbitrator,
    skill_router,
)

ALL_12_CAPABILITIES: tuple[str, ...] = (
    "recover-intent",
    "hunt-smartscripts",
    "compose-now",
    "tune-jev",
    "unhollow",
    "specialize",
    "shatter",
    "truth-check",
    "autopilot-org",
    "reopen-ideas",
    "distill-mind",
    "handoff-capsule",
)

ALL_8_ENVELOPE_TYPES: tuple[str, ...] = (
    "IntentGapBundleV1",
    "UnhollowPlanV1",
    "SquadForgeManifestV1",
    "ShatterSlicePlanV1",
    "TruthCheckReceiptV1",
    "HuntedToolManifestV1",
    "TrialBriefV1",
    "MicroMindBlueprintV1",
)


@dataclass(frozen=True)
class CapabilitySpec:
    name: str
    description: str
    autonomic_hooks: tuple[str, ...]
    produces: tuple[str, ...]
    consumes: tuple[str, ...]
    event_types: tuple[str, ...]
    patterns: tuple[str, ...]
    priority: int
    cli_verb: str | None = None
    mcp_tool: str | None = None
    jev_gate_pack: str | None = None
    requires_jev: bool = False
    offline_fallback: str | None = None


CAPABILITY_SPECS: tuple[CapabilitySpec, ...] = (
    CapabilitySpec(
        name="recover-intent",
        description="Recover unmined repository intent at session start.",
        autonomic_hooks=("SessionStart",),
        produces=("IntentGapBundleV1",),
        consumes=(),
        event_types=("session_start",),
        patterns=("brownfield", "intent", "session"),
        priority=10,
        cli_verb="recover-intent",
        jev_gate_pack="recover_intent_gate",
        requires_jev=True,
        offline_fallback="escalate",
    ),
    CapabilitySpec(
        name="reopen-ideas",
        description="Surface dropped or deferred ideas during session start.",
        autonomic_hooks=("SessionStart",),
        produces=("IntentGapBundleV1",),
        consumes=(),
        event_types=("idea_audit",),
        patterns=("deferred", "dropped", "graveyard"),
        priority=20,
        cli_verb="reopen-ideas",
    ),
    CapabilitySpec(
        name="hunt-smartscripts",
        description="Detect repeated workflow friction and emit tool manifests.",
        autonomic_hooks=("PreInvocation",),
        produces=("HuntedToolManifestV1",),
        consumes=("IntentGapBundleV1",),
        event_types=("prompt_friction",),
        patterns=("friction", "repeated", "manual"),
        priority=30,
        cli_verb="hunt-smartscripts",
    ),
    CapabilitySpec(
        name="compose-now",
        description="Compose hunted tools into executable workflows.",
        autonomic_hooks=("PreToolUse",),
        produces=("SquadForgeManifestV1",),
        consumes=("HuntedToolManifestV1",),
        event_types=("tool_compose",),
        patterns=("compose", "tool", "workflow"),
        priority=40,
        mcp_tool="compose_now",
    ),
    CapabilitySpec(
        name="tune-jev",
        description="Emit hypothesis-driven Jev tuning trial briefs.",
        autonomic_hooks=("PostToolUse",),
        produces=("TrialBriefV1",),
        consumes=("TruthCheckReceiptV1",),
        event_types=("calibration_drift",),
        patterns=("drift", "tune", "calibration"),
        priority=50,
        jev_gate_pack="tune_jev_gate",
        requires_jev=True,
        offline_fallback="hold",
    ),
    CapabilitySpec(
        name="unhollow",
        description="Replace hollow stubs with real behavior.",
        autonomic_hooks=("PreToolUse",),
        produces=("UnhollowPlanV1",),
        consumes=("IntentGapBundleV1",),
        event_types=("stub_detected",),
        patterns=("stub", "hollow", "todo"),
        priority=25,
        cli_verb="unhollow",
    ),
    CapabilitySpec(
        name="specialize",
        description="Forge specialized squad manifests for domain work.",
        autonomic_hooks=("bus",),
        produces=("SquadForgeManifestV1",),
        consumes=("UnhollowPlanV1",),
        event_types=("squad_request",),
        patterns=("specialize", "squad", "domain"),
        priority=35,
        cli_verb="specialize",
    ),
    CapabilitySpec(
        name="shatter",
        description="Decompose multi-subsystem work into AST-disjoint slices.",
        autonomic_hooks=("wave",),
        produces=("ShatterSlicePlanV1",),
        consumes=("UnhollowPlanV1",),
        event_types=("wave_plan",),
        patterns=("multi-subsystem", "shatter", "slice"),
        priority=15,
        cli_verb="shatter",
    ),
    CapabilitySpec(
        name="truth-check",
        description="Verify claims with command receipts before completion.",
        autonomic_hooks=("PostToolUse", "Stop"),
        produces=("TruthCheckReceiptV1",),
        consumes=("ShatterSlicePlanV1", "TrialBriefV1"),
        event_types=("verify_claim", "session_stop"),
        patterns=("verify", "receipt", "truth"),
        priority=12,
        cli_verb="truth-check",
    ),
    CapabilitySpec(
        name="autopilot-org",
        description="Coordinate autonomous org waves across subsystems.",
        autonomic_hooks=("autopilot",),
        produces=("ShatterSlicePlanV1",),
        consumes=("SquadForgeManifestV1",),
        event_types=("autopilot_tick",),
        patterns=("autopilot", "tick", "dispatch"),
        priority=18,
        cli_verb="autopilot-org",
    ),
    CapabilitySpec(
        name="distill-mind",
        description="Blueprint specialist micro-models from validated squads.",
        autonomic_hooks=("bus",),
        produces=("MicroMindBlueprintV1",),
        consumes=("SquadForgeManifestV1",),
        event_types=("distill_request",),
        patterns=("distill", "micro-mind", "blueprint"),
        priority=45,
        cli_verb="distill-mind",
    ),
    CapabilitySpec(
        name="handoff-capsule",
        description="Emit stop-time handoff capsule summarizing verified state.",
        autonomic_hooks=("Stop",),
        produces=("TruthCheckReceiptV1",),
        consumes=("TruthCheckReceiptV1",),
        event_types=("capsule_emit",),
        patterns=("capsule", "handoff", "stop"),
        priority=60,
        cli_verb="handoff-capsule",
    ),
)

# Events covering all 8 lifecycle boundaries and all 12 capabilities.
BOUNDARY_EVENTS: tuple[tuple[str, dict[str, Any], tuple[str, ...]], ...] = (
    (
        "SessionStart",
        {"event_type": "session_start", "text": "brownfield intent scan at session start"},
        ("recover-intent",),
    ),
    (
        "SessionStart",
        {"event_type": "idea_audit", "text": "revisit dropped and deferred graveyard ideas"},
        ("reopen-ideas",),
    ),
    (
        "PreInvocation",
        {"event_type": "prompt_friction", "text": "repeated manual friction detected"},
        ("hunt-smartscripts",),
    ),
    (
        "PreToolUse",
        {"event_type": "stub_detected", "text": "hollow stub todo found in handler"},
        ("unhollow",),
    ),
    (
        "PreToolUse",
        {"event_type": "tool_compose", "text": "compose tool workflow from hunted manifest"},
        ("compose-now",),
    ),
    (
        "PostToolUse",
        {"event_type": "calibration_drift", "text": "calibration drift detected, tune gate"},
        ("tune-jev",),
    ),
    (
        "PostToolUse",
        {"event_type": "verify_claim", "text": "verify claim receipt for completed slice"},
        ("truth-check",),
    ),
    (
        "bus",
        {"event_type": "squad_request", "text": "specialize squad for domain work"},
        ("specialize",),
    ),
    (
        "bus",
        {"event_type": "distill_request", "text": "distill micro-mind blueprint from traces"},
        ("distill-mind",),
    ),
    (
        "wave",
        {"event_type": "wave_plan", "text": "shatter multi-subsystem wave into disjoint slice plan"},
        ("shatter",),
    ),
    (
        "autopilot",
        {"event_type": "autopilot_tick", "text": "autopilot tick ready to dispatch wave"},
        ("autopilot-org",),
    ),
    (
        "Stop",
        {"event_type": "capsule_emit", "text": "emit handoff capsule on stop"},
        ("handoff-capsule",),
    ),
)


def _git(repo_root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo_root: Path, files: dict[str, str]) -> Path:
    repo_root.mkdir(parents=True, exist_ok=True)
    # Keep runtime .ops/ artifacts out of tracked git history.
    all_files = {".gitignore": ".ops/\n", **files}
    for rel_path, content in all_files.items():
        target = repo_root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    _git(repo_root, "init")
    _git(repo_root, "config", "user.email", "crucible@example.invalid")
    _git(repo_root, "config", "user.name", "Crucible Bot")
    _git(repo_root, "add", "-A")
    _git(repo_root, "commit", "-m", "initial synthetic commit")
    return repo_root


def _render_skill_md(spec: CapabilitySpec) -> str:
    lines = [
        "---",
        f"name: {spec.name}",
        f"description: {spec.description}",
        f"autonomic_hooks: [{', '.join(spec.autonomic_hooks)}]",
        f"produces: [{', '.join(spec.produces)}]",
        f"consumes: [{', '.join(spec.consumes)}]",
        f"event_types: [{', '.join(spec.event_types)}]",
        f"patterns: [{', '.join(spec.patterns)}]",
        f"priority: {spec.priority}",
    ]
    if spec.cli_verb:
        lines.append(f"cli_verb: {spec.cli_verb}")
    if spec.mcp_tool:
        lines.append(f"mcp_tool: {spec.mcp_tool}")
    if spec.jev_gate_pack:
        lines.append(f"jev_gate_pack: {spec.jev_gate_pack}")
    if spec.requires_jev:
        lines.append("requires_jev: true")
    if spec.offline_fallback:
        lines.append(f"offline_fallback: {spec.offline_fallback}")
    lines.extend(["---", "", f"# {spec.name}", "", spec.description, ""])
    return "\n".join(lines)


def _install_skill_manifests(
    repo_root: Path,
    specs: tuple[CapabilitySpec, ...] = CAPABILITY_SPECS,
) -> Path:
    for spec in specs:
        skill_md = repo_root / ".ops" / "skills" / spec.name / "SKILL.md"
        skill_md.parent.mkdir(parents=True, exist_ok=True)
        skill_md.write_text(_render_skill_md(spec), encoding="utf-8", newline="\n")
    index_path, _ = manifest_indexer.write_skills_mesh_index(repo_root)
    return index_path


def _build_polyglot_repos(base_dir: Path) -> dict[str, Path]:
    py_repo = _init_git_repo(
        base_dir / "poly_python",
        {
            "pyproject.toml": (
                "[project]\n"
                'name = "acme-billing-py"\n'
                'version = "0.1.0"\n'
                'requires-python = ">=3.11"\n'
            ),
            "src/app/service.py": (
                "def calculate_total(items: list[float]) -> float:\n"
                "    # TODO: replace stub discount logic\n"
                "    return sum(items)\n"
            ),
            "tests/test_service.py": (
                "from src.app.service import calculate_total\n\n"
                "def test_calculate_total() -> None:\n"
                "    assert calculate_total([1.5, 2.5]) == 4.0\n"
            ),
        },
    )
    ts_repo = _init_git_repo(
        base_dir / "poly_typescript",
        {
            "package.json": json.dumps(
                {
                    "name": "acme-ui-ts",
                    "version": "0.1.0",
                    "type": "module",
                    "scripts": {"build": "tsc"},
                },
                indent=2,
            )
            + "\n",
            "tsconfig.json": json.dumps(
                {
                    "compilerOptions": {
                        "target": "ES2022",
                        "module": "ESNext",
                        "strict": True,
                    }
                },
                indent=2,
            )
            + "\n",
            "src/index.ts": (
                "export function greet(name: string): string {\n"
                "  return `hello ${name}`;\n"
                "}\n"
            ),
        },
    )
    rs_repo = _init_git_repo(
        base_dir / "poly_rust",
        {
            "Cargo.toml": (
                "[package]\n"
                'name = "acme-core-rs"\n'
                'version = "0.1.0"\n'
                'edition = "2021"\n'
            ),
            "src/lib.rs": (
                "pub fn add(left: usize, right: usize) -> usize {\n"
                "    left + right\n"
                "}\n"
            ),
        },
    )
    return {"python": py_repo, "typescript": ts_repo, "rust": rs_repo}


@pytest.fixture()
def polyglot_repos(tmp_path: Path) -> dict[str, Path]:
    repos = _build_polyglot_repos(tmp_path)
    for repo in repos.values():
        _install_skill_manifests(repo)
    return repos


def _make_sample_payload(schema_type: str, repo_root: Path, base_sha: str) -> dict[str, Any]:
    samples: dict[str, dict[str, Any]] = {
        "IntentGapBundleV1": {
            "repo_root": repo_root.as_posix(),
            "intent_summary": "Recovered unmined polyglot intent gaps",
            "gaps": [{"gap_id": "g-1", "verdict": "HOLLOWED_OUT", "summary": "stub discount"}],
            "confidence": 0.91,
        },
        "UnhollowPlanV1": {
            "target_scope": "src/",
            "findings": ["placeholder discount calculation"],
            "steps": ["implement discount tier table", "add unit test"],
            "risk_level": "low",
            "estimated_files": 2,
        },
        "SquadForgeManifestV1": {
            "squad_id": "sq-polyglot-01",
            "roles": ["author", "verifier"],
            "mission": "Harden cross-language service boundaries",
            "owned_globs": ["src/**"],
        },
        "ShatterSlicePlanV1": {
            "slices": [{"id": "s1", "files": ["src/service.py"]}, {"id": "s2", "files": ["tests/test_service.py"]}],
            "base_sha": base_sha,
            "disjoint_verified": True,
        },
        "TruthCheckReceiptV1": {
            "claim": "All 12 capabilities dispatched cleanly",
            "verdict": "PASS",
            "evidence": ["pytest_exit_0"],
            "checked_utc": "2026-12-28T06:30:00Z",
            "exit_code": 0,
        },
        "HuntedToolManifestV1": {
            "tool_name": "poly-lint-runner",
            "entrypoint": "scripts/poly_lint.py",
            "capabilities": ["lint", "format-check"],
            "version": "1.0.0",
        },
        "TrialBriefV1": {
            "hypothesis": "Tighter threshold cuts false escalations by 20%",
            "metrics": ["precision", "recall"],
            "pass_criteria": "precision >= 0.90 and recall >= 0.85",
            "timeout_seconds": 60,
        },
        "MicroMindBlueprintV1": {
            "model_id": "mm-poly-triage-v1",
            "objective": "Classify cross-language failure signatures",
            "input_schema": {"error_text": "str"},
            "output_schema": {"category": "str"},
        },
    }
    return samples[schema_type]


class TestManifestIndexerPolyglot:
    """Dynamic discovery from synthetic .ops/skills/*/SKILL.md across 3 languages."""

    @pytest.mark.parametrize("lang", ["python", "typescript", "rust"])
    def test_indexes_all_12_capabilities_and_derives_edges(
        self, polyglot_repos: dict[str, Path], lang: str
    ) -> None:
        repo = polyglot_repos[lang]
        index = manifest_indexer.load_skills_mesh_index(repo)
        assert index is not None
        assert index["schema_version"] == manifest_indexer.SCHEMA_VERSION
        assert index["diagnostics"] == []
        assert index["node_count"] == len(ALL_12_CAPABILITIES)
        indexed_names = {node["name"] for node in index["nodes"]}
        assert indexed_names == set(ALL_12_CAPABILITIES)
        # All 8 lifecycle boundaries are represented in the inverted hooks index.
        assert set(autonomic_dispatcher.LIFECYCLE_BOUNDARIES).issubset(
            set(index["hooks_index"].keys())
        )
        # Directed edges are synthesized strictly from produces -> consumes.
        assert index["edge_count"] > 0
        edge_pairs = {(e["from_capability"], e["to_capability"], e["artifact_type"]) for e in index["edges"]}
        assert ("recover-intent", "unhollow", "IntentGapBundleV1") in edge_pairs
        assert ("unhollow", "shatter", "UnhollowPlanV1") in edge_pairs
        assert ("shatter", "truth-check", "ShatterSlicePlanV1") in edge_pairs
        assert ("hunt-smartscripts", "compose-now", "HuntedToolManifestV1") in edge_pairs
        # Tracked files in the synthetic polyglot repo remain spotless.
        assert _git(repo, "status", "--porcelain") == ""

    def test_zero_hardcoded_skill_registry_novel_skill_discovered_and_dispatched(
        self, polyglot_repos: dict[str, Path]
    ) -> None:
        repo = polyglot_repos["python"]
        novel_spec = CapabilitySpec(
            name="custom-polyglot-auditor",
            description="Novel synthetic capability not known to Fractalpus core.",
            autonomic_hooks=("wave",),
            produces=("TruthCheckReceiptV1",),
            consumes=("ShatterSlicePlanV1",),
            event_types=("novel_audit",),
            patterns=("polyglot-audit",),
            priority=5,
            cli_verb="custom-polyglot-auditor",
        )
        _install_skill_manifests(repo, (*CAPABILITY_SPECS, novel_spec))
        fired: list[str] = []
        dispatcher = autonomic_dispatcher.AutonomicDispatcher(
            repo_root=repo,
            handlers={
                novel_spec.name: lambda boundary, event, rule: fired.append(f"{boundary}:{rule.skill_name}"),
            },
        )
        receipt = dispatcher.dispatch(
            "wave",
            {"event_type": "novel_audit", "text": "run polyglot-audit on wave"},
        )
        assert receipt.status == "ok"
        assert receipt.matched_skills == (novel_spec.name,)
        assert fired == [f"wave:{novel_spec.name}"]


class TestAutonomous12CapabilityDispatch:
    """All 12 capabilities fire autonomously across all 8 lifecycle boundaries."""

    @pytest.mark.parametrize("lang", ["python", "typescript", "rust"])
    def test_all_12_capabilities_fire_without_slash_commands(
        self, polyglot_repos: dict[str, Path], lang: str
    ) -> None:
        repo = polyglot_repos[lang]
        fired_by_skill: dict[str, list[str]] = {}
        receipts: list[autonomic_dispatcher.DispatchReceipt] = []

        def _make_handler(name: str):
            def _handle(boundary: str, event: dict[str, Any], rule: autonomic_dispatcher.ReflexRule) -> dict[str, Any]:
                fired_by_skill.setdefault(name, []).append(boundary)
                return {"skill": name, "boundary": boundary, "lang": lang}
            return _handle

        dispatcher = autonomic_dispatcher.AutonomicDispatcher(
            repo_root=repo,
            handlers={name: _make_handler(name) for name in ALL_12_CAPABILITIES},
            jev_evaluator=lambda boundary, event, rules: {
                "outcome": "act",
                "model": HOSTED_JEV_MODEL_ID,
                "confidence": 0.93,
            },
            receipt_sink=receipts.append,
        )

        seen_boundaries: set[str] = set()
        for boundary, event, expected_skills in BOUNDARY_EVENTS:
            seen_boundaries.add(boundary)
            receipt = dispatcher.dispatch(boundary, event)
            assert receipt.status == "ok", f"{lang} {boundary} {event}: {receipt.to_dict()}"
            assert receipt.matched_skills == expected_skills
            assert receipt.jev_verdict.outcome == "act"
            assert receipt.jev_verdict.model == HOSTED_JEV_MODEL_ID

        assert seen_boundaries == set(autonomic_dispatcher.LIFECYCLE_BOUNDARIES)
        assert set(ALL_12_CAPABILITIES).issubset(fired_by_skill)
        assert len(receipts) == len(BOUNDARY_EVENTS)
        assert _git(repo, "status", "--porcelain") == ""

    def test_jev_three_outcome_gating_act_escalate_hold(
        self, polyglot_repos: dict[str, Path]
    ) -> None:
        repo = polyglot_repos["typescript"]
        executed: list[str] = []

        def _handler(boundary: str, event: dict[str, Any], rule: autonomic_dispatcher.ReflexRule) -> str:
            executed.append(f"{rule.skill_name}:{event.get('envelope_id')}")
            return "ran"

        event_base = {"event_type": "session_start", "text": "brownfield intent check"}

        # 1. act -> executes handler
        disp_act = autonomic_dispatcher.AutonomicDispatcher(
            repo_root=repo,
            handlers={"recover-intent": _handler},
            jev_evaluator=lambda b, e, r: {"outcome": "act", "model": HOSTED_JEV_MODEL_ID},
        )
        r_act = disp_act.dispatch("SessionStart", {**event_base, "envelope_id": "env-act"})
        assert r_act.status == "ok"
        assert r_act.jev_verdict.outcome == "act"
        assert executed == ["recover-intent:env-act"]

        # 2. escalate -> defers without silent execution
        disp_esc = autonomic_dispatcher.AutonomicDispatcher(
            repo_root=repo,
            handlers={"recover-intent": _handler},
            jev_evaluator=lambda b, e, r: {"outcome": "escalate", "model": HOSTED_JEV_MODEL_ID},
        )
        r_esc = disp_esc.dispatch("SessionStart", {**event_base, "envelope_id": "env-esc"})
        assert r_esc.status == "escalated"
        assert r_esc.jev_verdict.outcome == "escalate"
        assert all(h.status == "skipped_escalated" for h in r_esc.handler_outcomes)
        assert executed == ["recover-intent:env-act"]

        # 3. hold -> suppresses execution
        disp_hold = autonomic_dispatcher.AutonomicDispatcher(
            repo_root=repo,
            handlers={"recover-intent": _handler},
            jev_evaluator=lambda b, e, r: {"outcome": "hold", "model": HOSTED_JEV_MODEL_ID},
        )
        r_hold = disp_hold.dispatch("SessionStart", {**event_base, "envelope_id": "env-hold"})
        assert r_hold.status == "held"
        assert r_hold.jev_verdict.outcome == "hold"
        assert all(h.status == "skipped_held" for h in r_hold.handler_outcomes)
        assert executed == ["recover-intent:env-act"]

    def test_fail_open_handler_isolation_preserves_sibling_execution(
        self, polyglot_repos: dict[str, Path]
    ) -> None:
        repo = polyglot_repos["rust"]
        sibling_ran: list[str] = []

        def _boom(boundary: str, event: dict[str, Any], rule: autonomic_dispatcher.ReflexRule) -> None:
            raise RuntimeError("simulated handler crash")

        def _ok(boundary: str, event: dict[str, Any], rule: autonomic_dispatcher.ReflexRule) -> str:
            sibling_ran.append(rule.skill_name)
            return "ok"

        dispatcher = autonomic_dispatcher.AutonomicDispatcher(
            repo_root=repo,
            rules=(
                autonomic_dispatcher.ReflexRule(
                    skill_name="unhollow",
                    boundaries=("PreToolUse",),
                    priority=10,
                ),
                autonomic_dispatcher.ReflexRule(
                    skill_name="compose-now",
                    boundaries=("PreToolUse",),
                    priority=20,
                ),
            ),
            handlers={"unhollow": _boom, "compose-now": _ok},
        )
        receipt = dispatcher.dispatch("PreToolUse", {"event_type": "tool_use", "text": "edit"})
        assert receipt.status == "partial_error"
        assert sibling_ran == ["compose-now"]
        by_skill = {h.skill_name: h.status for h in receipt.handler_outcomes}
        assert by_skill == {"unhollow": "error", "compose-now": "executed"}
        assert any("simulated handler crash" in err for err in receipt.errors)


class TestReflexArbitratorAndCycleBreaking:
    """Causal cycle breaking (A -> B -> A), depth guard, and semantic-delta dedup."""

    def test_cycle_breaker_and_semantic_delta_deduplication(self) -> None:
        arb = reflex_arbitrator.ReflexArbitrator(max_depth=4)
        node_a = ("repo-py", "unhollow", "env-1")
        node_b = ("repo-py", "shatter", "env-2")

        # First A accepted
        r1 = arb.evaluate_one(
            reflex_arbitrator.ReflexCandidate(
                root="repo-py",
                capability_name="unhollow",
                envelope_id="env-1",
                event_surface="PreToolUse",
                payload={"diff": "v1"},
                priority=10,
            )
        )
        assert r1.accepted is True
        assert r1.status == "accepted"

        # Identical payload hash deduplicated
        r_dup = arb.evaluate_one(
            reflex_arbitrator.ReflexCandidate(
                root="repo-py",
                capability_name="unhollow",
                envelope_id="env-1-retry",
                event_surface="PreToolUse",
                payload={"diff": "v1"},
                priority=10,
            )
        )
        assert r_dup.accepted is False
        assert r_dup.status == "deduplicated"

        # A -> B accepted
        r2 = arb.evaluate_one(
            reflex_arbitrator.ReflexCandidate(
                root="repo-py",
                capability_name="shatter",
                envelope_id="env-2",
                event_surface="wave",
                payload={"slices": 2},
                priority=20,
                visited_chain=r1.visited_chain,
            )
        )
        assert r2.accepted is True
        assert r2.visited_chain == (node_a, node_b)

        # A -> B -> A blocked as causal cycle
        r_cycle = arb.evaluate_one(
            reflex_arbitrator.ReflexCandidate(
                root="repo-py",
                capability_name="unhollow",
                envelope_id="env-1",
                event_surface="PreToolUse",
                payload={"diff": "v2"},
                priority=10,
                visited_chain=r2.visited_chain,
            )
        )
        assert r_cycle.accepted is False
        assert r_cycle.status == "blocked_cycle"
        assert r_cycle.cycle_node == node_a

        # Mutated semantic payload with fresh identity is accepted
        r_fresh = arb.evaluate_one(
            reflex_arbitrator.ReflexCandidate(
                root="repo-py",
                capability_name="unhollow",
                envelope_id="env-3",
                event_surface="PreToolUse",
                payload={"diff": "v2-real-change"},
                priority=10,
            )
        )
        assert r_fresh.accepted is True
        assert r_fresh.status == "accepted"

    def test_reentrant_dispatch_cycle_is_broken_by_dispatcher(
        self, polyglot_repos: dict[str, Path]
    ) -> None:
        repo = polyglot_repos["python"]
        calls: list[str] = []
        nested_receipts: list[autonomic_dispatcher.DispatchReceipt] = []

        dispatcher_ref: list[autonomic_dispatcher.AutonomicDispatcher] = []

        def _handler_a(boundary: str, event: dict[str, Any], rule: autonomic_dispatcher.ReflexRule) -> str:
            calls.append("A")
            nested = dispatcher_ref[0].dispatch(
                "wave",
                {"event_type": "wave_plan", "text": "shatter multi-subsystem", "envelope_id": "cyc-b"},
            )
            nested_receipts.append(nested)
            return "a-done"

        def _handler_b(boundary: str, event: dict[str, Any], rule: autonomic_dispatcher.ReflexRule) -> str:
            calls.append("B")
            nested = dispatcher_ref[0].dispatch(
                "PreToolUse",
                {"event_type": "stub_detected", "text": "hollow stub todo", "envelope_id": "cyc-a"},
            )
            nested_receipts.append(nested)
            return "b-done"

        dispatcher = autonomic_dispatcher.AutonomicDispatcher(
            repo_root=repo,
            handlers={"unhollow": _handler_a, "shatter": _handler_b},
        )
        dispatcher_ref.append(dispatcher)

        top = dispatcher.dispatch(
            "PreToolUse",
            {"event_type": "stub_detected", "text": "hollow stub todo", "envelope_id": "cyc-a"},
        )
        assert top.status == "ok"
        assert calls == ["A", "B"]
        assert any(r.status == "suppressed" for r in nested_receipts)


class TestArtifactHandoffEnvelopes:
    """All 8 typed cross-organ envelopes propagate cleanly and fail closed when malformed."""

    def test_all_8_builtin_schemas_registered_and_chain_validly(
        self, polyglot_repos: dict[str, Path]
    ) -> None:
        repo = polyglot_repos["python"]
        base_sha = _git(repo, "rev-parse", "HEAD")
        registered = {s["schema_type"] for s in artifact_handoff.list_envelope_schemas()}
        assert set(ALL_8_ENVELOPE_TYPES).issubset(registered)

        # Chain recover-intent -> unhollow -> shatter -> truth-check
        env_intent = artifact_handoff.build_envelope(
            "IntentGapBundleV1",
            producer="recover-intent",
            payload=_make_sample_payload("IntentGapBundleV1", repo, base_sha),
        )
        env_unhollow = artifact_handoff.build_envelope(
            "UnhollowPlanV1",
            producer="unhollow",
            root_id=env_intent["root_id"],
            parent_envelope_id=env_intent["envelope_id"],
            payload=_make_sample_payload("UnhollowPlanV1", repo, base_sha),
        )
        env_shatter = artifact_handoff.build_envelope(
            "ShatterSlicePlanV1",
            producer="shatter",
            root_id=env_intent["root_id"],
            parent_envelope_id=env_unhollow["envelope_id"],
            payload=_make_sample_payload("ShatterSlicePlanV1", repo, base_sha),
        )
        env_truth = artifact_handoff.build_envelope(
            "TruthCheckReceiptV1",
            producer="truth-check",
            root_id=env_intent["root_id"],
            parent_envelope_id=env_shatter["envelope_id"],
            payload=_make_sample_payload("TruthCheckReceiptV1", repo, base_sha),
        )
        for env in (env_intent, env_unhollow, env_shatter, env_truth):
            res = artifact_handoff.assert_valid_envelope(env)
            assert res.ok is True
            assert env["root_id"] == env_intent["root_id"]

        # Verify remaining 4 schemas too (HuntedToolManifestV1, SquadForgeManifestV1, TrialBriefV1, MicroMindBlueprintV1)
        for schema_type in (
            "HuntedToolManifestV1",
            "SquadForgeManifestV1",
            "TrialBriefV1",
            "MicroMindBlueprintV1",
        ):
            env = artifact_handoff.build_envelope(
                schema_type,
                producer="crucible",
                payload=_make_sample_payload(schema_type, repo, base_sha),
            )
            assert artifact_handoff.validate_envelope(env, expected_type=schema_type).ok is True

    def test_malformed_and_tampered_envelopes_fail_closed_in_dispatcher(
        self, polyglot_repos: dict[str, Path]
    ) -> None:
        repo = polyglot_repos["typescript"]
        base_sha = _git(repo, "rev-parse", "HEAD")
        executed: list[str] = []

        valid_env = artifact_handoff.build_envelope(
            "UnhollowPlanV1",
            producer="unhollow",
            payload=_make_sample_payload("UnhollowPlanV1", repo, base_sha),
        )
        tampered_env = dict(valid_env)
        tampered_env["payload"] = {**valid_env["payload"], "target_scope": "tampered/"}

        missing_field_env = {**valid_env, "payload": {"target_scope": "src/"}}
        wrong_version_env = {**valid_env, "schema_version": "V99"}

        dispatcher = autonomic_dispatcher.AutonomicDispatcher(
            repo_root=repo,
            handlers={"shatter": lambda b, e, r: executed.append(r.skill_name)},
        )

        # Valid envelope proceeds and executes
        r_ok = dispatcher.dispatch(
            "wave",
            {"event_type": "wave_plan", "text": "shatter multi-subsystem", "envelope": valid_env},
        )
        assert r_ok.status == "ok"
        assert executed == ["shatter"]

        # Malformed/tampered envelopes fail closed with zero handler execution
        for bad_env in (tampered_env, missing_field_env, wrong_version_env):
            r_bad = dispatcher.dispatch(
                "wave",
                {"event_type": "wave_plan", "text": "shatter multi-subsystem", "envelope": bad_env},
            )
            assert r_bad.status == "invalid_envelope"
            assert r_bad.jev_verdict.outcome == "hold"
            assert all(h.status == "skipped_invalid_envelope" for h in r_bad.handler_outcomes)
        assert executed == ["shatter"]


class TestRouterPortalsAndRecoverIntentBridge:
    """End-to-end routing, portal projection, and brownfield SessionStart bridge."""

    def test_router_follows_artifact_edges_and_breaks_ties_with_jev_model_ssot(
        self, polyglot_repos: dict[str, Path]
    ) -> None:
        repo = polyglot_repos["python"]
        # After unhollow emits UnhollowPlanV1, both shatter and specialize consume it.
        # Equalize node priorities when verifying the Jev choice tie-breaker because
        # skill_router treats higher numeric priority as higher weight (whereas
        # autonomic_dispatcher sorts lower numeric priority first).
        base_graph = skill_router.load_skill_graph(repo_root=repo)
        tied_nodes = {
            name: skill_router.SkillNode(
                name=node.name,
                produces=node.produces,
                consumes=node.consumes,
                autonomic_hooks=node.autonomic_hooks,
                signals=node.signals,
                description=node.description,
                priority=1.0,
                enabled=node.enabled,
                metadata=dict(node.metadata),
            )
            for name, node in base_graph.nodes.items()
        }
        tied_graph = skill_router.SkillGraph(
            nodes=tied_nodes,
            edges=base_graph.edges,
            schema_version=base_graph.schema_version,
            source_path=base_graph.source_path,
        )
        receipt = skill_router.route_next_skill(
            graph=tied_graph,
            repo_root=repo,
            completed_skill="unhollow",
            emitted_artifacts=("UnhollowPlanV1",),
            hook_event="wave",
            jev_choice_scores={"shatter": 0.82, "specialize": 0.18},
            emit_receipt=False,
        )
        assert receipt.selected_skill == "shatter"
        assert receipt.tie_breaker_source == "jev_choice"
        assert receipt.model == HOSTED_JEV_MODEL_ID
        assert "truth-check" in receipt.followup_chain

        # Also verify direct index loading against the polyglot .ops/skills_mesh_index.json.
        direct_receipt = skill_router.route_next_skill(
            repo_root=repo,
            completed_skill="unhollow",
            emitted_artifacts=("UnhollowPlanV1",),
            hook_event="wave",
            emit_receipt=False,
        )
        assert direct_receipt.selected_skill in {"shatter", "specialize"}

        fb = skill_router.emit_feedback_event(receipt, repo_root=repo, outcome="verified")
        assert fb["persisted"] is True
        assert Path(fb["feedback_path"]).is_file()
        assert _git(repo, "status", "--porcelain") == ""

    @pytest.mark.parametrize("lang", ["python", "typescript", "rust"])
    def test_skill_portals_project_all_12_and_discover_typed_edges(
        self, polyglot_repos: dict[str, Path], lang: str
    ) -> None:
        repo = polyglot_repos[lang]
        dispatcher = autonomic_dispatcher.AutonomicDispatcher(repo_root=repo)
        portals, edges = dispatcher.discover_mesh_portals()
        portal_ids = {p.id for p in portals}
        assert portal_ids == {f"skill:{name}" for name in ALL_12_CAPABILITIES}
        edge_pairs = {(e["source"], e["target"]) for e in edges}
        assert ("skill:recover-intent", "skill:unhollow") in edge_pairs
        assert ("skill:unhollow", "skill:shatter") in edge_pairs
        assert ("skill:shatter", "skill:truth-check") in edge_pairs
        assert ("skill:hunt-smartscripts", "skill:compose-now") in edge_pairs

    @pytest.mark.parametrize("lang", ["python", "typescript", "rust"])
    def test_recover_intent_bridge_classifies_polyglot_brownfield_and_gates_handoffs(
        self, polyglot_repos: dict[str, Path], lang: str
    ) -> None:
        repo = polyglot_repos[lang]
        signals = recover_intent_bridge.detect_repo_signals(repo, probe_git=True)
        assert signals.repo_kind == "brownfield"
        assert signals.has_git_history is True
        assert signals.commit_count >= 1

        gaps = [
            {"gap_id": "g-hollow", "verdict": "HOLLOWED_OUT", "summary": "stub handler"},
            {"gap_id": "g-friction", "verdict": "REPEATED_FRICTION", "summary": "manual workflow"},
            {"gap_id": "g-dropped", "verdict": "DROPPED", "summary": "deferred prior idea"},
            {"gap_id": "g-big", "verdict": "MULTI_SUBSYSTEM", "summary": "oversized module"},
        ]

        dispatched_targets: list[str] = []
        receipt_act = recover_intent_bridge.run_session_start_recover_intent_bridge(
            repo,
            gaps=gaps,
            probe_git=True,
            live_jev=True,
            jev_transport=lambda payload: {"model": HOSTED_JEV_MODEL_ID, "outcome": "act"},
            dispatcher=lambda handoff: dispatched_targets.append(handoff.target_skill),
        )
        assert receipt_act.ok is True
        assert receipt_act.should_trigger is True
        assert receipt_act.gate.outcome == "act"
        assert receipt_act.gate.model == HOSTED_JEV_MODEL_ID
        assert set(dispatched_targets) == {"hunt-smartscripts", "reopen-ideas", "shatter", "unhollow"}
        # Every emitted handoff serializes to a valid IntentGapBundleV1 envelope.
        for handoff in receipt_act.handoffs:
            env = handoff.to_envelope()
            assert artifact_handoff.validate_envelope(env, expected_type="IntentGapBundleV1").ok is True

        # Hold gate suppresses all downstream dispatches.
        held_targets: list[str] = []
        receipt_hold = recover_intent_bridge.run_session_start_recover_intent_bridge(
            repo,
            gaps=gaps,
            probe_git=True,
            live_jev=True,
            jev_transport=lambda payload: {"model": HOSTED_JEV_MODEL_ID, "outcome": "hold"},
            dispatcher=lambda handoff: held_targets.append(handoff.target_skill),
        )
        assert receipt_hold.gate.outcome == "hold"
        assert held_targets == []
        assert all(h.status == "held" for h in receipt_hold.handoffs)
        assert _git(repo, "status", "--porcelain") == ""


class TestShippedManifestCompatibility:
    """Integration regression against the real bundled repository skill manifests."""

    @staticmethod
    def _copy_bundled_skills(tmp_path: Path) -> Path:
        import shutil

        repo_root = Path(__file__).resolve().parent.parent
        dst = tmp_path / "isolated_shipped"
        shutil.copytree(repo_root / "skills", dst / "skills")
        return dst

    def test_shipped_repo_manifests_index_cleanly_without_mutation(
        self, tmp_path: Path
    ) -> None:
        isolated = self._copy_bundled_skills(tmp_path)
        index = manifest_indexer.build_skills_mesh_index(isolated)
        assert index["diagnostics"] == []
        assert index["node_count"] >= 1
        rules, errors = autonomic_dispatcher.parse_index_payload(index)
        assert errors == []
        assert isinstance(rules, list)

    def test_shipped_repo_manifests_yield_nonzero_dispatch_rules(
        self, tmp_path: Path
    ) -> None:
        isolated = self._copy_bundled_skills(tmp_path)
        index = manifest_indexer.build_skills_mesh_index(isolated)
        rules, errors = autonomic_dispatcher.parse_index_payload(index)
        assert errors == []
        assert len(rules) > 0
        # Verify snake_case hook normalization maps shipped skills onto canonical boundaries.
        boundaries = {b for rule in rules for b in rule.boundaries}
        assert "SessionStart" in boundaries
        assert "PreInvocation" in boundaries
        # Dispatch a real SessionStart event and verify telemetry persists to the ledger.
        executed: list[str] = []
        session_skill = next(
            r.skill_name for r in rules if "SessionStart" in r.boundaries
        )
        dispatcher = autonomic_dispatcher.AutonomicDispatcher(
            repo_root=isolated,
            rules=rules,
            handlers={session_skill: lambda b, e, r: executed.append(r.skill_name)},
            jev_evaluator=lambda b, e, rs: {"outcome": "act", "model": HOSTED_JEV_MODEL_ID},
        )
        receipt = dispatcher.dispatch(
            "SessionStart", {"event_type": "session_start", "text": "brownfield check"}
        )
        assert receipt.status == "ok"
        assert session_skill in executed
        from fractalpus.skills_mesh.mesh_telemetry import SkillsMeshTelemetryLedger

        ledger = SkillsMeshTelemetryLedger(repo_root=isolated)
        summary = ledger.summarize()
        assert summary.total_events >= 1
        assert session_skill in summary.by_capability
        # Phase separation: wave_plan must NOT run post_wave-only skills and vice versa.
        wave_plan_skills = {
            r.skill_name
            for r in rules
            if "wave" in r.boundaries and (not r.event_types or "wave_plan" in r.event_types)
        }
        post_wave_skills = {
            r.skill_name
            for r in rules
            if "wave" in r.boundaries and (not r.event_types or "post_wave" in r.event_types)
        }
        assert "shatter" in wave_plan_skills
        assert "hunt-smartscripts" not in wave_plan_skills
        assert "hunt-smartscripts" in post_wave_skills
        assert "shatter" not in post_wave_skills
        # Verify synthetic (non-live) Jev verdicts are excluded from calibration
        # while executed-without-improvement skills stay visible as stuck.
        import shutil

        iso_disabled = tmp_path / "iso_disabled"
        shutil.copytree(isolated / "skills", iso_disabled / "skills")
        disp_off = autonomic_dispatcher.AutonomicDispatcher(
            repo_root=iso_disabled,
            rules=rules,
            handlers={session_skill: lambda b, e, r: "ran"},
            enable_jev=False,
        )
        r_off = disp_off.dispatch(
            "SessionStart", {"event_type": "session_start", "text": "brownfield check"}
        )
        assert r_off.status == "ok"
        summary_off = SkillsMeshTelemetryLedger(repo_root=iso_disabled).summarize()
        assert summary_off.jev_distribution["total"] == 0
        stuck_names = {entry["capability"] for entry in summary_off.stuck_capabilities}
        assert session_skill in stuck_names

    def test_phase_alias_dispatch_and_structured_hooks_preserve_phase(
        self, tmp_path: Path
    ) -> None:
        isolated = self._copy_bundled_skills(tmp_path)
        index = manifest_indexer.build_skills_mesh_index(isolated)
        rules, errors = autonomic_dispatcher.parse_index_payload(index)
        assert errors == []
        fired: list[str] = []
        disp = autonomic_dispatcher.AutonomicDispatcher(
            repo_root=isolated,
            rules=rules,
            handlers={
                r.skill_name: (lambda b, e, rule: fired.append(rule.skill_name))
                for r in rules
            },
            jev_evaluator=lambda b, e, rs: {"outcome": "act", "model": HOSTED_JEV_MODEL_ID},
        )
        # Direct phase alias dispatch("wave_plan", {}) must match shatter and NOT hunt-smartscripts.
        r_plan = disp.dispatch("wave_plan", {})
        assert r_plan.status == "ok"
        assert "shatter" in fired
        assert "hunt-smartscripts" not in fired
        # Conflicting phase event_type must fail cleanly without running opposite-phase handlers.
        fired.clear()
        r_conflict = disp.dispatch("wave_plan", {"event_type": "post_wave"})
        assert r_conflict.status == "error"
        assert fired == []
        # Structured dict/list hook forms must also preserve post_wave phase restriction.
        struct_rules, struct_errs = autonomic_dispatcher.parse_index_payload(
            {
                "nodes": [
                    {"name": "dict-post", "autonomic_hooks": {"post_wave": True}},
                    {"name": "list-post", "autonomic_hooks": [{"boundary": "post_wave"}]},
                ]
            }
        )
        assert struct_errs == []
        fired_struct: list[str] = []
        struct_disp = autonomic_dispatcher.AutonomicDispatcher(
            rules=struct_rules,
            handlers={
                "dict-post": lambda b, e, r: fired_struct.append("dict-post"),
                "list-post": lambda b, e, r: fired_struct.append("list-post"),
            },
            jev_evaluator=lambda b, e, rs: {"outcome": "act", "model": HOSTED_JEV_MODEL_ID},
        )
        struct_disp.dispatch("wave_plan", {})
        assert fired_struct == []
        struct_disp.dispatch("post_wave", {})
        assert set(fired_struct) == {"dict-post", "list-post"}
