"""Behavioral and invariant tests for emergent specialization and squads."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.specialization_selector import (
    CORE_WORKFLOW_ROLES,
    JEV_HOSTED_MODEL_ID,
    RoleOutcomeEventV1,
    SelectionCandidateV1,
    SelectionReceiptV1,
    SpecializationStore,
    discover_repo_domains,
    estimate_jev_hosted_cost_usd,
    evolve_and_select_squad,
    evolve_store_live,
    probe_repo_stack,
    resolve_shared_specialization_dir,
    score_candidates_with_hosted_jev,
)
from fractalpus.topology_ledger import canonical_json_sha256

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_public_hygiene  # noqa: E402
import specialization_eval_arena  # noqa: E402


def _make_outcome(
    *,
    idx: int,
    role_id: str,
    task_family: str,
    passed: bool,
    recorded_utc: str,
) -> RoleOutcomeEventV1:
    return RoleOutcomeEventV1(
        schema_version="1.0",
        event_id=f"evt-{task_family}-{idx}",
        outcome_link_id=f"lnk-{task_family}-{idx}",
        receipt_id=f"rcpt-{task_family}-{idx}",
        conversation_id=f"conv-{idx}",
        role_id=role_id,
        overlay_ids=(),
        prompt_sha256="a" * 64,
        task_family=task_family,
        verified_pass=passed,
        first_pass_merge=passed,
        ci_passed=passed,
        independent_verifier_passed=passed,
        rework_cycles=0 if passed else 2,
        coordination_overhead_steps=1 if passed else 4,
        token_cost_usd=0.01,
        latency_sec=1.2,
        predicted_confidence=0.85 if passed else 0.75,
        utilized_behavior_verified=passed,
        recorded_utc=recorded_utc,
    )


def test_worktree_store_redirects_only_for_linked_git_worktree(tmp_path: Path) -> None:
    non_git_store = tmp_path / "plain_repo" / ".ops" / "specialization"
    non_git_store.mkdir(parents=True)
    assert resolve_shared_specialization_dir(non_git_store) == non_git_store.resolve()

    main_repo = tmp_path / "main_repo"
    main_repo.mkdir()
    subprocess.run(["git", "init", str(main_repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(main_repo), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(main_repo), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    (main_repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(main_repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(main_repo), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )

    linked_wt = tmp_path / "linked_wt"
    subprocess.run(
        ["git", "-C", str(main_repo), "worktree", "add", "-b", "wt-branch", str(linked_wt)],
        check=True,
        capture_output=True,
    )

    wt_store = linked_wt / ".ops" / "specialization"
    expected_shared = (main_repo / ".ops" / "specialization").resolve()
    assert resolve_shared_specialization_dir(wt_store) == expected_shared
    assert resolve_shared_specialization_dir(wt_store, resolve_worktree=False) == wt_store.resolve()


def test_live_auto_evolution_promotes_rejects_and_decays(tmp_path: Path) -> None:
    store_dir = tmp_path / "spec_store"
    store = SpecializationStore(store_dir)
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat().replace("+00:00", "Z")
    expired_iso = (now - timedelta(days=30)).isoformat().replace("+00:00", "Z")

    # Passing cluster -> should promote ACTIVE overlay + squad.
    for i in range(4):
        store.ingest_outcome_event(
            _make_outcome(
                idx=i,
                role_id="builder",
                task_family="rust_core",
                passed=True,
                recorded_utc=now_iso,
            )
        )

    # Failing cluster -> should be recorded in negative_ledger.jsonl.
    for i in range(4):
        store.ingest_outcome_event(
            _make_outcome(
                idx=10 + i,
                role_id="builder",
                task_family="flaky_legacy",
                passed=False,
                recorded_utc=now_iso,
            )
        )

    # Seed an expired overlay to confirm TTL decay.
    expired_overlay = {
        "overlay_id": "ovl-expired-demo",
        "base_role_affinity": "builder",
        "task_families": ["old_domain"],
        "state": "ACTIVE",
        "instructions": "Handle old_domain files carefully and verify invariants before editing.",
        "instructions_sha256": "a" * 64,
        "boundary_firewall_receipt_sha256": "b" * 64,
        "non_applicability_bounds": ["Do not modify unrelated modules."],
        "expiry_utc": expired_iso,
        "created_utc": expired_iso,
        "updated_utc": expired_iso,
    }
    overlays_path = store_dir / "overlays.jsonl"
    overlays_path.parent.mkdir(parents=True, exist_ok=True)
    with overlays_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(expired_overlay) + "\n")

    summary = evolve_store_live(
        store,
        repo_root=tmp_path,
        now_utc=now_iso,
        min_cluster_outcomes=3,
        min_pass_rate=0.7,
        ttl_days=14,
    )
    assert isinstance(summary, dict)

    overlays = [
        json.loads(line)
        for line in overlays_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    active_overlays = [o for o in overlays if str(o.get("state")).upper() == "ACTIVE"]
    assert active_overlays, f"Expected at least one ACTIVE overlay, got {overlays}"
    allowed_states = {
        "PROPOSED",
        "SHADOW",
        "CANARY",
        "ACTIVE",
        "REJECTED",
        "ROLLED_BACK",
        "EXPIRED",
        "RETIRED",
    }
    for ovl in active_overlays:
        _ovl_id, errors = check_public_hygiene._validate_emergent_overlay_entry(
            ovl, CORE_WORKFLOW_ROLES, allowed_states
        )
        assert not errors, f"Hygiene errors for {_ovl_id}: {errors}"

    expired_after = [o for o in overlays if o.get("overlay_id") == "ovl-expired-demo"]
    assert not expired_after or str(expired_after[0].get("state")).upper() != "ACTIVE"

    neg_path = store_dir / "negative_ledger.jsonl"
    assert neg_path.exists()
    neg_rows = [
        json.loads(line)
        for line in neg_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert neg_rows, "Expected failing cluster to be recorded in negative_ledger.jsonl"

    squads_path = store_dir / "squads.jsonl"
    assert squads_path.exists()
    squad_rows = [
        json.loads(line)
        for line in squads_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert squad_rows, "Expected evolved squads in squads.jsonl"


def test_hosted_jev_scorer_receipt_and_unkeyed_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "dummy-api-key-fixture")
    candidates = [
        {"candidate_key": "builder::core", "role": "builder", "description": "Core Rust builder"},
        {"candidate_key": "review::core", "role": "review", "description": "Core reviewer"},
    ]

    def fake_http_post(url: str, headers: dict, payload: dict, timeout_s: float) -> dict:
        assert "authorization" in {k.lower() for k in headers}
        qids = list((payload.get("questions") or {}).keys())
        answers = {}
        for idx, qid in enumerate(qids):
            answers[qid] = 0.91 if idx == 0 else 0.42
        return {
            "id": "jev-call-abc123",
            "model": JEV_HOSTED_MODEL_ID,
            "usage": {"input_tokens": 1200, "output_tokens": 80},
            "answers": answers,
            "rationale": "builder::core best matches the edit task.",
        }

    ops_dir = tmp_path / ".ops"
    res = score_candidates_with_hosted_jev(
        "rust_core",
        "Implement feature in crates/core/lib.rs",
        candidates,
        ops_dir=ops_dir,
        http_post=fake_http_post,
    )
    assert res.backend == "jev_hosted", f"Unexpected fallback_reason={res.fallback_reason!r}"
    assert res.backend != "jev_local"
    assert res.call_id == "jev-call-abc123"
    assert res.cost_provenance == "hosted_api_receipt"
    expected_cost = estimate_jev_hosted_cost_usd(1200, 80)
    assert res.cost_usd == pytest.approx(expected_cost)
    assert res.scores["builder::core"] == pytest.approx(0.91)

    # Unkeyed fallback must report local_fallback with zero cost.
    monkeypatch.setenv("JEV_API_KEY", "")
    fb = score_candidates_with_hosted_jev(
        "rust_core",
        "Implement feature in crates/core/lib.rs",
        candidates,
        ops_dir=tmp_path / ".ops_no_key",
        local_config_path=tmp_path / "nonexistent.json",
    )
    assert fb.backend == "local_fallback"
    assert fb.backend != "jev_local"
    assert fb.cost_usd == 0.0
    assert fb.cost_provenance == "deterministic_rule"


def test_selection_receipt_from_dict_legacy_and_hosted_jev_integrity() -> None:
    candidate = SelectionCandidateV1(
        role="builder",
        overlay_ids=(),
        fit_score=0.9,
        prior_outcome_score=0.8,
        dylan_importance=0.75,
        uncertainty=0.1,
        combined_score=0.88,
        eligible=True,
        reject_reason="",
    )
    legacy_payload = {
        "schema_version": "1.0",
        "receipt_id": "rcpt-legacy-1",
        "outcome_link_id": "lnk-legacy-1",
        "conversation_id": "conv-1",
        "task_signature": "sig-legacy",
        "task_family": "rust_core",
        "selection_arm": "specialist",
        "level": "L3",
        "candidates": [candidate.to_dict()],
        "chosen_role": "builder",
        "chosen_overlay_ids": [],
        "native_agent_type": "worker",
        "confidence": 0.88,
        "abstain_threshold": 0.55,
        "abstained_to_generalist": False,
        "abstention_reason": "",
        "rationale": "Strong fit",
        "scorer_backend": "local_fallback",
        "fallback_reason": "missing_key",
        "prompt_version": "v1",
        "delivered_prompt_sha256": "c" * 64,
        "boundary_check_passed": True,
        "created_utc": "2026-01-01T00:00:00Z",
    }
    legacy_payload["receipt_sha256"] = canonical_json_sha256(legacy_payload)
    legacy = SelectionReceiptV1.from_dict(legacy_payload)
    assert legacy.receipt_id == "rcpt-legacy-1"
    assert legacy.receipt_sha256 == legacy_payload["receipt_sha256"]
    assert legacy.jev_call_id is None

    hosted_payload = dict(legacy_payload)
    hosted_payload.pop("receipt_sha256", None)
    hosted_payload.update(
        {
            "receipt_id": "rcpt-hosted-1",
            "scorer_backend": "jev_hosted",
            "fallback_reason": "",
            "jev_call_id": "jev-call-xyz",
            "jev_model": JEV_HOSTED_MODEL_ID,
            "jev_input_tokens": 500,
            "jev_latency_ms": 140.0,
            "scoring_cost_usd": estimate_jev_hosted_cost_usd(500, 0),
            "cost_provenance": "hosted_api_receipt",
        }
    )
    hosted_payload["receipt_sha256"] = canonical_json_sha256(hosted_payload)
    hosted = SelectionReceiptV1.from_dict(hosted_payload)
    assert hosted.receipt_id == "rcpt-hosted-1"
    assert hosted.jev_call_id == "jev-call-xyz"
    assert hosted.cost_provenance == "hosted_api_receipt"
    assert hosted.receipt_sha256 == hosted_payload["receipt_sha256"]


def test_polyglot_repo_synthesizes_bespoke_domains_and_squads(tmp_path: Path) -> None:
    repo = tmp_path / "polyglot_repo"
    (repo / "crates" / "engine" / "src").mkdir(parents=True)
    (repo / "crates" / "engine" / "Cargo.toml").write_text(
        '[package]\nname = "engine"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (repo / "crates" / "engine" / "src" / "lib.rs").write_text(
        "pub fn transcode() {}\n", encoding="utf-8"
    )
    (repo / "media").mkdir(parents=True)
    (repo / "media" / "pipeline.sh").write_text(
        "ffmpeg -i input.mp4 -c:v libx264 output.mp4\n", encoding="utf-8"
    )
    (repo / "web" / "src").mkdir(parents=True)
    (repo / "web" / "package.json").write_text(
        json.dumps({"name": "web", "dependencies": {"react": "^19.0.0", "typescript": "^5.0.0"}}),
        encoding="utf-8",
    )
    (repo / "web" / "src" / "App.tsx").write_text(
        "export const App = () => <div>ok</div>;\n", encoding="utf-8"
    )
    (repo / "svc").mkdir(parents=True)
    (repo / "svc" / "go.mod").write_text("module example.com/svc\n\ngo 1.22\n", encoding="utf-8")
    (repo / "svc" / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")

    signals = probe_repo_stack(repo)
    assert len(signals) >= 3
    domains = discover_repo_domains(
        "Polyglot pipeline update",
        "Coordinate Rust, FFmpeg, React/TS, and Go changes",
        owned_globs=("crates/**", "media/**", "web/**", "svc/**"),
        repo_root=repo,
    )
    assert len(domains) >= 3

    result = evolve_and_select_squad(
        "Polyglot pipeline update",
        "Coordinate Rust, FFmpeg, React/TS, and Go changes",
        owned_globs=("crates/**", "media/**", "web/**", "svc/**"),
        store_dir=tmp_path / "poly_store",
        repo_root=repo,
    )
    assert isinstance(result, dict)
    blueprint = result["squad"]
    assert blueprint.members


def test_unlimited_disjoint_squad_builders_and_overlap_guard(tmp_path: Path) -> None:
    repo = tmp_path / "many_domains"
    domain_dirs = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta"]
    for d in domain_dirs:
        p = repo / d
        p.mkdir(parents=True)
        (p / "main.py").write_text(f"VALUE = '{d}'\n", encoding="utf-8")

    result = evolve_and_select_squad(
        "Multi-service parallel update",
        "Update all 6 disjoint services in parallel",
        owned_globs=[f"{d}/**" for d in domain_dirs],
        store_dir=tmp_path / "many_store",
        repo_root=repo,
    )
    blueprint = result["squad"]
    assert len(blueprint.members) > 4

    ok, errors = specialization_eval_arena._check_disjoint_member_globs(
        [
            {"member_id": "m1", "owned_globs": ["src/**"]},
            {"member_id": "m2", "owned_globs": ["src/main.rs"]},
        ]
    )
    assert not ok
    assert errors, "Expected overlap between src/** and src/main.rs to be caught"
