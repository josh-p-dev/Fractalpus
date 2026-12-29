"""Hostile red-team behavioral tests for Wave-4B #4068 Semantic Belief Revision."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.consolidation.belief_pr_gate import evaluate_zombie_belief_gate
from fractalpus.consolidation.belief_retraction import TTLBeliefRetractionManager
from fractalpus.consolidation.belief_transaction import (
    BeliefTransactionCoordinator,
    PropagationOp,
    sha256_file,
)
from fractalpus.consolidation.invariant_extractor import (
    CausalInvariant,
    InvariantValidationError,
    extract_invariant,
    extract_invariants_batch,
)
from fractalpus.consolidation.semantic_fanout import (
    MultiSurfaceBeliefIndexer,
    SemanticFanoutEngine,
)
from fractalpus.consolidation.supersession_graph import BeliefSupersessionGraph


def test_invariant_extraction_roundtrip_and_validation() -> None:
    inv = extract_invariant(
        {
            "event_id": "evt-001",
            "statement": "Never throttle parallel workers with arbitrary slot caps.",
            "scope": "swarm",
            "ttl_sec": 7200,
            "created_at_utc": "2026-06-01T12:00:00Z",
            "tags": ["concurrency", "workers"],
        }
    )
    assert inv.polarity == "forbid"
    assert inv.scope == "swarm"
    assert inv.ttl_sec == 7200
    assert inv.expiry_utc == "2026-06-01T14:00:00Z"
    assert inv.claim_id.startswith("inv-")
    assert len(inv.evidence_hash) == 64

    reconstructed = CausalInvariant.from_dict(inv.to_dict())
    assert reconstructed == inv

    batch = extract_invariants_batch(
        [
            {"statement": "Always verify SHA-256 checksums after write.", "polarity": 1},
            {"statement": "Avoid busy polling loops on background tasks.", "polarity": "avoid"},
        ]
    )
    assert len(batch) == 2
    assert batch[0].polarity == "require"
    assert batch[1].polarity == "avoid"

    with pytest.raises(InvariantValidationError):
        extract_invariant({"statement": "   "})
    with pytest.raises(InvariantValidationError):
        extract_invariant({"statement": "Valid statement", "polarity": "invalid_mode"})
    with pytest.raises(InvariantValidationError):
        extract_invariant({"statement": "Valid statement", "ttl_sec": 0})


def test_paraphrased_belief_correction_fans_out_across_distinct_surface_vocabularies(
    tmp_path: Path,
) -> None:
    (tmp_path / "hooks").mkdir()
    (tmp_path / "tablets").mkdir()
    (tmp_path / "skills").mkdir()

    (tmp_path / "hooks" / "pre_dispatch.py").write_text(
        "# Enforce a strict ceiling quota on simultaneous tabs during fanout.\n"
        "# Unrelated formatting note for markdown headings.\n",
        encoding="utf-8",
    )
    (tmp_path / "tablets" / "concurrency_tablet.md").write_text(
        "- Clamp maximum worker threads to a bounded slot limit.\n",
        encoding="utf-8",
    )
    (tmp_path / "skills" / "runner_skill.md").write_text(
        "Always throttle concurrent workers with a hard cap.\n",
        encoding="utf-8",
    )

    correction = extract_invariant(
        {
            "statement": "Forbid arbitrary parallelism limits and allow unbounded concurrent execution.",
            "scope": "global",
            "polarity": "forbid",
        }
    )

    entries = MultiSurfaceBeliefIndexer(tmp_path).index()
    plan = SemanticFanoutEngine(entries).plan_fanout(correction, threshold=0.20)

    matched_surfaces = {m.entry.surface_type for m in plan.matches}
    assert {"hooks", "tablets", "skills"}.issubset(matched_surfaces)
    assert all(m.combined_score >= 0.20 for m in plan.matches)
    assert any(m.contradiction_hint == "polarity_conflict" for m in plan.matches)


def test_mid_propagation_fault_triggers_100_percent_atomic_sha256_rollback(
    tmp_path: Path,
) -> None:
    hook_file = tmp_path / "hooks" / "guard.py"
    tablet_file = tmp_path / "tablets" / "policy.md"
    new_skill_file = tmp_path / "skills" / "new_overlay.md"
    hook_file.parent.mkdir(parents=True)
    tablet_file.parent.mkdir(parents=True)

    hook_file.write_text("# Original hook rule\nRULE = 'v1'\n", encoding="utf-8")
    tablet_file.write_text("# Original tablet policy\n- keep v1\n", encoding="utf-8")

    pre_hook_bytes = hook_file.read_bytes()
    pre_tablet_bytes = tablet_file.read_bytes()
    pre_hook_sha = sha256_file(hook_file)
    pre_tablet_sha = sha256_file(tablet_file)

    def _faulting_propagator(_path: Path, _op: PropagationOp) -> bytes:
        raise RuntimeError("injected_disk_fault_mid_transaction")

    coordinator = BeliefTransactionCoordinator()
    receipt = coordinator.execute(
        [
            PropagationOp(
                surface_type="hooks",
                file_path=str(hook_file),
                claim_id="inv-rollback-test",
                statement="Updated hook rule v2",
            ),
            PropagationOp(
                surface_type="skills",
                file_path=str(new_skill_file),
                claim_id="inv-rollback-test",
                statement="Newly created skill overlay",
            ),
            PropagationOp(
                surface_type="tablets",
                file_path=str(tablet_file),
                claim_id="inv-rollback-test",
                statement="Updated tablet rule v2",
                propagator=_faulting_propagator,
            ),
        ]
    )

    assert receipt.committed is False
    assert receipt.rolled_back is True
    assert receipt.failed_surface == "tablets"
    assert "injected_disk_fault_mid_transaction" in (receipt.error or "")

    assert hook_file.read_bytes() == pre_hook_bytes
    assert tablet_file.read_bytes() == pre_tablet_bytes
    assert sha256_file(hook_file) == pre_hook_sha
    assert sha256_file(tablet_file) == pre_tablet_sha
    assert not new_skill_file.exists()
    assert receipt.verified_post_sha256[str(hook_file.resolve())] == pre_hook_sha
    assert receipt.verified_post_sha256[str(tablet_file.resolve())] == pre_tablet_sha


def test_expired_ttl_beliefs_auto_retract_transitively_and_preserve_unrelated(
    tmp_path: Path,
) -> None:
    sup_graph = BeliefSupersessionGraph(tmp_path / "supersession.jsonl")
    manager = TTLBeliefRetractionManager(supersession_graph=sup_graph)

    manager.register_belief(
        "belief-root-expired",
        "Legacy cache bypass for old parser.",
        ttl_sec=120,
        created_at_utc="2026-06-01T00:00:00Z",
    )
    manager.register_belief(
        "belief-dep-1",
        "Skip cache validation when legacy bypass is enabled.",
        premise_ids=("belief-root-expired",),
        created_at_utc="2026-06-01T00:00:00Z",
    )
    manager.register_belief(
        "belief-dep-2",
        "Emit legacy bypass telemetry counter.",
        premise_ids=("belief-dep-1",),
        created_at_utc="2026-06-01T00:00:00Z",
    )
    manager.register_belief(
        "belief-unrelated-active",
        "Always enforce atomic SHA-256 rollback on transaction failure.",
        ttl_sec=86400,
        created_at_utc="2026-06-01T00:00:00Z",
    )

    sweep = manager.run_wave_closeout_sweep(now_utc="2026-06-01T00:10:00Z")
    assert sweep.verify_signature() is True
    assert "belief-root-expired" in sweep.expired_roots
    assert set(sweep.transitively_retracted) == {"belief-dep-1", "belief-dep-2"}
    assert sweep.active_survivors == ("belief-unrelated-active",)

    assert manager.get_belief("belief-root-expired").status == "retracted"
    assert manager.get_belief("belief-dep-1").status == "retracted"
    assert manager.get_belief("belief-dep-2").status == "retracted"
    assert manager.get_belief("belief-unrelated-active").status == "active"


def test_pre_pr_zombie_belief_gate_blocks_reintroduction_and_passes_clean_diff() -> None:
    registry = [
        {
            "claim_id": "inv-zombie-01",
            "statement": "Use busy polling loops to watch background workers.",
            "status": "retracted",
            "replacement_claim_id": "inv-push-02",
            "replacement_statement": "Use reactive push notifications instead of polling.",
        },
        {
            "claim_id": "inv-zombie-02",
            "statement": "Enforce hard cap on parallel workers.",
            "status": "superseded",
            "replacement_claim_id": "inv-unlimited-03",
            "replacement_statement": "Govern concurrency dynamically without hard caps.",
        },
    ]

    bad_diff = (
        "--- a/docs/workflow.md\n"
        "+++ b/docs/workflow.md\n"
        "@@ -10,2 +10,4 @@\n"
        " Existing context line\n"
        "+Use busy polling loops to watch background workers.\n"
        "+Also reference inv-zombie-02 in legacy docs.\n"
    )
    bad_report = evaluate_zombie_belief_gate(registry=registry, diff_text=bad_diff)
    assert bad_report.ok is False
    assert len(bad_report.violations) == 2
    assert all(v.remediation_diff.startswith("--- a/docs/workflow.md") for v in bad_report.violations)
    assert bad_report.violations[0].replacement_claim_id == "inv-push-02"

    clean_diff = (
        "--- a/docs/workflow.md\n"
        "+++ b/docs/workflow.md\n"
        "@@ -10,1 +10,2 @@\n"
        " Existing context line\n"
        "+Verify SHA-256 digests on every surface transaction.\n"
    )
    clean_report = evaluate_zombie_belief_gate(registry=registry, diff_text=clean_diff)
    assert clean_report.ok is True
    assert len(clean_report.violations) == 0

    malformed_report = evaluate_zombie_belief_gate(
        registry=[{"claim_id": "", "statement": "broken", "status": "unknown"}],
        diff_text=clean_diff,
    )
    assert malformed_report.ok is False
    assert malformed_report.error is not None


def test_cli_verify_and_long_inline_input_json() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-belief-revision",
            "verify",
            "--json",
            "--fail-on-violation",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"CLI verify failed: {proc.stderr}\n{proc.stdout}"
    data = json.loads(proc.stdout)
    assert {"ok", "checks"}.issubset(data.keys())
    assert data["ok"] is True

    # >300-char inline --input-json must not trigger Linux ENAMETOOLONG / OSError
    long_payload = json.dumps(
        {
            "event_id": "evt-long-inline",
            "statement": "Forbid arbitrary concurrency caps across all swarm workers and surface propagators.",
            "scope": "swarm",
            "polarity": "forbid",
            "evidence": "x" * 350,
        }
    )
    assert len(long_payload) > 300
    proc_extract = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-belief-revision",
            "extract",
            "--input-json",
            long_payload,
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_extract.returncode == 0, f"CLI extract failed: {proc_extract.stderr}\n{proc_extract.stdout}"
    extract_data = json.loads(proc_extract.stdout)
    assert extract_data["ok"] is True
    assert extract_data["invariant"]["polarity"] == "forbid"

    long_gate_payload = json.dumps(
        {
            "registry": [
                {
                    "claim_id": "inv-old-long",
                    "statement": "Legacy rule " + ("detail " * 50),
                    "status": "expired",
                }
            ],
            "diff_text": "--- a/docs/a.md\n+++ b/docs/a.md\n@@ -1,1 +1,2 @@\n ok\n+clean line\n",
        }
    )
    assert len(long_gate_payload) > 300
    proc_gate = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-belief-revision",
            "pr-gate",
            "--input-json",
            long_gate_payload,
            "--fail-on-violation",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_gate.returncode == 0, f"CLI pr-gate failed: {proc_gate.stderr}\n{proc_gate.stdout}"
    gate_data = json.loads(proc_gate.stdout)
    assert gate_data["ok"] is True
