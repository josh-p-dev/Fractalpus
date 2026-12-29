"""Behavioral verification for Gap #4 (Issue #4413 / Epic #4409):

1. Live hosted Jev scorer wiring (honest offline/unkeyed fallback vs hosted receipt).
2. Top-K domain-matched overlay pruning (prevents 93-overlay prompt blast & stale cul-* IDs).
3. Real squad outcome attribution (no -0.995873 synergy bug on zero attempts; matches 5D fields).
4. Live RoutingEconomy wiring in role_routing_cell.route_model_for_role.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.bus_cells import role_routing_cell
from fractalpus.specialization.jev_scorer import JevCandidateScoreResult
from fractalpus.specialization.selector import (
    MAX_ATTACHED_OVERLAYS,
    select_specialist,
)
from fractalpus.squads.catalog import SPECIATED_SQUAD_CATALOG
from fractalpus.squads.speciation_engine import (
    SpeciationEngine,
    cluster_domains_with_jev,
    run_speciation_cycle,
    scan_repo_stack_telemetry,
)


def _make_overlay(
    overlay_id: str,
    *,
    role: str = "builder",
    families: tuple[str, ...] = ("general",),
    keywords: tuple[str, ...] = (),
) -> dict[str, object]:
    return {
        "overlay_id": overlay_id,
        "base_role_affinity": role,
        "applicability_task_families": list(families),
        "keywords": list(keywords),
        "state": "ACTIVE",
        "instructions": f"Domain instructions for {overlay_id} " * 5,
    }


def test_jev_scorer_disabled_by_config(monkeypatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "sk-" + "test-fake-key-12345678")
    receipt = select_specialist(
        task_text="Fix blood effect handler compilation",
        task_family="blood_native",
        candidates=[{"role": "builder", "task_families": ["blood_native"]}],
        use_jev="auto",
        config={"jev": {"enabled": False}},
    )
    assert receipt.scorer_backend == "local_fallback"
    assert receipt.fallback_reason == "jev_disabled_offline_default"


def test_jev_scorer_honest_unkeyed_fallback(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    receipt = select_specialist(
        task_text="Fix python backend timeout handling",
        task_family="python_backend",
        candidates=[{"role": "builder", "task_families": ["python_backend"]}],
        use_jev="auto",
        repo_root=tmp_path,
    )
    assert receipt.scorer_backend == "local_fallback"
    assert receipt.fallback_reason == "jev_unkeyed"


def test_jev_scorer_uses_hosted_when_key_configured(monkeypatch, tmp_path: Path) -> None:
    key_file = tmp_path / "jev.key"
    key_file.write_text("sk-" + "test-hosted-key-abcdef", encoding="utf-8")
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.local.json").write_text(
        json.dumps({"jev_key_file": str(key_file)}),
        encoding="utf-8",
    )
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    fake_result = JevCandidateScoreResult(
        scores={"0:builder": 0.91},
        backend="jev_hosted",
        fallback_reason=None,
        call_id="jev-call-001",
        answered_model=HOSTED_JEV_MODEL_ID,
        input_tokens=120,
        latency_ms=42.5,
        cost_usd=0.00012,
        cost_provenance="hosted_api_receipt",
    )
    with patch(
        "fractalpus.specialization.selector.score_candidates_with_hosted_jev",
        return_value=fake_result,
    ) as mock_score:
        receipt = select_specialist(
            task_text="Fix blood effect handler compilation",
            task_family="blood_native",
            candidates=[{"role": "builder", "task_families": ["blood_native"]}],
            use_jev="auto",
            ops_dir=ops_dir,
            repo_root=tmp_path,
        )

    assert mock_score.called
    assert mock_score.call_args.kwargs["local_config_path"] == ops_dir / "fractalpus.local.json"
    assert receipt.scorer_backend == "jev_hosted"
    assert receipt.jev_model == HOSTED_JEV_MODEL_ID
    assert receipt.jev_call_id == "jev-call-001"
    assert receipt.cost_provenance == "hosted_api_receipt"


def test_speciation_cluster_domains_jev_modes(monkeypatch, tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    telemetry = scan_repo_stack_telemetry(tmp_path)

    r_off = cluster_domains_with_jev(telemetry, [], repo_root=tmp_path, use_jev=False)
    assert r_off.status == "skipped_offline"
    assert r_off.live_called is False

    monkeypatch.setenv("JEV_API_KEY", "")
    r_auto = cluster_domains_with_jev(telemetry, [], repo_root=tmp_path, use_jev="auto")
    assert r_auto.status == "unavailable"
    assert r_auto.error == "jev_unkeyed"
    assert r_auto.live_called is False


def test_overlay_blast_pruned_and_stale_cul_filtered() -> None:
    overlays: list[dict[str, object]] = []
    # Add 3 strongly matching blood_native overlays plus 1 extra (4 total).
    for i in range(4):
        overlays.append(
            _make_overlay(
                f"blood-native-squad_ov_{i}",
                families=("blood_native",),
                keywords=("blood", "handler", "effect"),
            )
        )
    # Add stale cul-* overlays and unrelated domain overlays up to 93 total.
    for prefix in (
        "cul-squad",
        "godot-gdscript-squad",
        "fractalpus-mojo-squad",
        "rust-win32-cul-squad",
    ):
        for i in range(23):
            if len(overlays) >= 93:
                break
            overlays.append(
                _make_overlay(
                    f"{prefix}_{i}",
                    families=(prefix.replace("-", "_"),),
                    keywords=("code", "test", "module", "fix", "handler"),
                )
            )
    assert len(overlays) == 93

    receipt = select_specialist(
        task_text="Fix blood effect handler module test",
        task_family="blood_native",
        candidates=[{"role": "builder"}],
        overlays=overlays,
        use_jev=False,
    )
    assert 1 <= len(receipt.chosen_overlay_ids) <= MAX_ATTACHED_OVERLAYS
    for ov_id in receipt.chosen_overlay_ids:
        assert ov_id.startswith("blood-native-squad_ov_")
        assert "cul" not in ov_id.lower()
        assert "godot" not in ov_id.lower()
        assert "mojo" not in ov_id.lower()


def test_catalog_browser_squad_display_name_purges_cul() -> None:
    by_id = {entry["squad_id"]: entry for entry in SPECIATED_SQUAD_CATALOG}
    assert "cul" not in by_id["browser-e2e-cul-squad"]["display_name"].lower()


def test_squad_fitness_zero_attempts_never_negative_synergy() -> None:
    engine = SpeciationEngine()
    squad = engine.birth_squad(
        "blood-native-squad",
        domain_signature="blood-native",
        task_families=("blood_native",),
        domain_files=("compiler/main.blood",),
    )
    solo_only_outcomes = [
        {
            "role_id": "coordinator",
            "task_family": "python_backend",
            "verified_pass": True,
            "token_cost_usd": 0.01,
            "latency_sec": 2.0,
        }
        for _ in range(5)
    ]
    fit = engine.evaluate_squad_fitness(squad, solo_only_outcomes)
    assert fit.n_attempts == 0
    assert fit.synergy_lift == 0.0


def test_squad_outcome_attribution_links_real_runs(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "engine.py").write_text("def run(): return 1\n", encoding="utf-8")
    spec_dir = tmp_path / ".ops" / "specialization"
    spec_dir.mkdir(parents=True)

    engine = SpeciationEngine()
    squad = engine.birth_squad(
        "python-backend-squad",
        domain_signature="python-backend",
        task_families=("python_backend",),
        domain_files=("pkg/engine.py",),
    )
    # Outcomes matching by semantic_task_family, overlay_id, and squad_id variants.
    outcomes = [
        {
            "event_id": "ev-1",
            "role_id": "builder",
            "squad_id": "python_backend_squad",
            "semantic_task_family": "python_backend",
            "task_family": "general",
            "verified_pass": True,
            "token_cost_usd": 0.02,
            "latency_sec": 3.0,
        },
        {
            "event_id": "ev-2",
            "role_id": "builder",
            "overlay_id": squad.members[1].overlay_id,
            "task_family": "general",
            "verified_pass": True,
            "token_cost_usd": 0.02,
            "latency_sec": 4.0,
        },
        {
            "event_id": "ev-3",
            "role_id": "python_backend_squad",
            "task_family": "python_backend",
            "verified_pass": False,
            "token_cost_usd": 0.03,
            "latency_sec": 5.0,
        },
    ]
    fit = engine.evaluate_squad_fitness(squad, outcomes)
    assert fit.n_attempts == 3
    assert fit.n_verified == 2
    assert abs(fit.pass_rate - (2.0 / 3.0)) < 1e-6

    (spec_dir / "squads.jsonl").write_text(
        json.dumps(squad.to_dict()) + "\n",
        encoding="utf-8",
    )
    (spec_dir / "role_outcomes.jsonl").write_text(
        "\n".join(json.dumps(o) for o in outcomes) + "\n",
        encoding="utf-8",
    )
    report = run_speciation_cycle(tmp_path, use_jev=False, persist=True)
    matched = [s for s in report.squads if s.squad_id == "python-backend-squad"]
    assert matched
    assert matched[0].evidence_count >= 3
    assert matched[0].squad_pass_rate > 0.0
    assert matched[0].causal_synergy_score > -0.5


def test_role_routing_wires_routing_economy_live(tmp_path: Path) -> None:
    role_routing_cell.reset_dispatch_policy_state()

    # Read-only probe must not write state file.
    role_routing_cell.route_model_for_role(
        "l2",
        "builder",
        cwd=tmp_path,
        title="Wire routing economy",
        brief_text="Score routing decisions with RoutingEconomy",
        emit_ledger=False,
        use_jev=False,
    )
    ro_policy = role_routing_cell.get_last_dispatch_policy()
    ro_econ = ro_policy.get("routing_economy")
    assert isinstance(ro_econ, dict)
    assert ro_econ.get("state_path") == ""
    assert not (tmp_path / ".ops" / "routing_economy_state.json").exists()

    # Live call invokes RoutingEconomy even without pre-existing state file.
    role_routing_cell.route_model_for_role(
        "l2",
        "builder",
        cwd=tmp_path,
        title="Wire routing economy",
        brief_text="Score routing decisions with RoutingEconomy",
        emit_ledger=True,
        use_jev=False,
    )
    live_policy = role_routing_cell.get_last_dispatch_policy()
    live_econ = live_policy.get("routing_economy")
    assert isinstance(live_econ, dict)
    assert live_econ.get("invoked") is True
    assert live_econ.get("mode") == "active"
    assert live_econ.get("state_path", "").endswith("routing_economy_state.json")
    assert (
        live_policy.get("selection_receipt", {}).get("routing_economy") == live_econ
    )
