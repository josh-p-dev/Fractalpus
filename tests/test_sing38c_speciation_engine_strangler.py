"""Behavioral & parity tests for SING-38C (#9939) speciation_engine strangler."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

from fractalpus.specialization import SpecializationStore
from fractalpus.squads import speciation_engine as spec_eng
from fractalpus.squads.speciation_cells import (
    fitness_scoring_cell,
    lineage_store_cell,
    roster_routing_cell,
    speciation_planner_cell,
)

FACADE_PATH = Path("fractalpus/squads/speciation_engine.py")
CELLS_DIR = Path("fractalpus/squads/speciation_cells")


def test_facade_loc_under_ceiling() -> None:
    lines = FACADE_PATH.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 850, f"speciation_engine.py is {len(lines)} LOC (> 850)"


def test_cells_import_without_loading_facade() -> None:
    """No cell module may import the speciation_engine facade (zero circular imports)."""
    for path in sorted(CELLS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert "speciation_engine" not in node.module, (
                    f"{path} imports facade module {node.module}"
                )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert "speciation_engine" not in alias.name, (
                        f"{path} imports facade module {alias.name}"
                    )


def test_fitness_scoring_and_divergence_split_behavior() -> None:
    engine = spec_eng.SpeciationEngine()
    squad = engine.birth_squad(
        "payments",
        domain_signature="payments",
        task_families=("billing", "refunds"),
        builder_globs=("src/billing/**", "src/refunds/**"),
    )
    outcomes = [
        {"squad_id": "payments-squad", "task_family": "billing", "verified_pass": True, "token_cost_usd": 0.1, "latency_sec": 2.0},
        {"squad_id": "payments-squad", "task_family": "billing", "verified_pass": True, "token_cost_usd": 0.2, "latency_sec": 4.0},
        {"squad_id": "payments-squad", "task_family": "refunds", "verified_pass": False, "token_cost_usd": 0.3, "latency_sec": 6.0},
        {"squad_id": "payments-squad", "task_family": "refunds", "verified_pass": False, "token_cost_usd": 0.2, "latency_sec": 4.0},
        {"squad_id": "other-squad", "task_family": "misc", "verified_pass": False, "token_cost_usd": 0.5, "latency_sec": 5.0},
    ]
    assert fitness_scoring_cell.outcome_matches_squad(outcomes[0], squad) is True
    assert fitness_scoring_cell.outcome_matches_squad(outcomes[4], squad) is False

    metrics = fitness_scoring_cell.evaluate_squad_fitness_impl(
        squad,
        outcomes,
        min_evidence=3,
        min_wilson_promote=0.1,
    )
    assert metrics.n_attempts == 4
    assert metrics.n_verified == 2
    assert metrics.pass_rate == 0.5
    assert metrics.solo_baseline_pass_rate == 0.0
    assert metrics.mean_cost_usd == pytest.approx(0.2)
    assert metrics.mean_latency_sec == pytest.approx(4.0)

    groups, spread = fitness_scoring_cell.compute_divergence_split_groups(
        squad,
        outcomes,
        min_branch_evidence=2,
        divergence_threshold=0.25,
    )
    assert groups == ["billing", "refunds"]
    assert spread == pytest.approx(1.0)

    children = speciation_planner_cell.specialize_and_split_impl(
        squad,
        outcomes,
        birth_fn=engine.birth_squad,
        min_branch_evidence=2,
        divergence_threshold=0.25,
    )
    assert [c.squad_id for c in children] == [
        "payments-billing-squad",
        "payments-refunds-squad",
    ]
    assert all(c.parent_squad_sha256 == squad.blueprint_sha256 for c in children)


def test_lineage_store_dedup_persist_and_prune(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    spec_dir = ops_dir / "specialization"
    spec_dir.mkdir(parents=True)

    outcomes_file = ops_dir / "role_outcomes.jsonl"
    outcomes_file.write_text(
        "\n".join(
            [
                json.dumps({"event_id": "e1", "squad_id": "alpha-squad", "verified_pass": False}),
                "{not-json",
                json.dumps({"event_id": "e1", "squad_id": "alpha-squad", "verified_pass": True}),
                json.dumps({"event_id": "e2", "squad_id": "alpha-squad", "verified_pass": False}),
                json.dumps({"event_id": "e3", "squad_id": "alpha-squad", "verified_pass": False}),
            ]
        ),
        encoding="utf-8",
    )
    loaded = lineage_store_cell.load_repo_outcomes_impl(tmp_path)
    assert [r["event_id"] for r in loaded] == ["e1", "e2", "e3"]

    engine = spec_eng.SpeciationEngine()
    squad = engine.birth_squad(
        "alpha",
        domain_signature="alpha",
        builder_globs=("src/alpha/**",),
    )
    store = SpecializationStore(spec_dir, resolve_worktree=False, auto_evolve=False, repo_root=tmp_path)
    store.save_overlays_jsonl([{"overlay_id": "external:keep", "instructions": "keep me"}])

    changed_first = lineage_store_cell.persist_speciation_state(store, [], [squad])
    assert changed_first is True
    changed_second = lineage_store_cell.persist_speciation_state(store, [squad], [squad])
    assert changed_second is False

    overlay_ids = {rec["overlay_id"] for rec in store.load_overlays_jsonl()}
    assert "external:keep" in overlay_ids
    assert any(oid.startswith("alpha-squad:") for oid in overlay_ids)

    fit = engine.evaluate_squad_fitness(squad, loaded, solo_baseline_pass_rate=0.6, min_evidence=3)
    updated, pruned_ids, actions = lineage_store_cell.prune_underperformers_impl(
        [squad],
        {squad.squad_id: fit},
        store=store,
        min_evidence=3,
    )
    assert pruned_ids == ["alpha-squad"]
    assert updated[0].state == "RETIRED"
    assert actions[0].action_type == "prune"
    assert (spec_dir / "negative_ledger.jsonl").is_file()


def test_roster_routing_and_monkeypatch_forwarding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "src" / "payments").mkdir(parents=True)
    (tmp_path / "src" / "payments" / "stripe.py").write_text("x = 1\n", encoding="utf-8")

    emitted: list[str] = []
    monkeypatch.setattr(
        spec_eng,
        "_emit_speciation_decision_effect",
        lambda **kwargs: emitted.append(kwargs["action"]),
    )

    report = spec_eng.run_speciation_cycle(tmp_path, use_jev=False, persist=True)
    assert report.persisted is True
    assert "run_speciation_cycle" in emitted

    s0_calls: list[str] = []

    def _fake_s0(op: str, payload: dict[str, object], repo_root: object = None) -> None:
        s0_calls.append(op)

    monkeypatch.setattr(spec_eng, "_invoke_squad_spec_s0", _fake_s0)

    resolved = spec_eng.resolve_squad_for_task(
        tmp_path,
        "payments stripe billing",
        owned_globs=("src/payments/stripe.py",),
    )
    assert resolved is not None
    assert "resolve_task" in s0_calls

    roster = roster_routing_cell.select_complementary_roster_impl(
        [
            {"member_id": "m1", "role": "builder", "skills": ["python"], "owned_globs": ["src/a/**"], "base_fitness": 0.9},
            {"member_id": "m2", "role": "builder", "skills": ["python"], "owned_globs": ["src/a/sub.py"], "base_fitness": 0.95},
            {"member_id": "m3", "role": "verifier", "skills": ["testing"], "owned_globs": ["tests/**"], "base_fitness": 0.7},
        ],
        required_skills=["python", "testing"],
        invoke_s0=lambda *_a, **_kw: None,
    )
    selected_ids = {item["member_id"] for item in roster["selected"]}
    assert "m2" in selected_ids  # higher base_fitness wins
    assert "m1" not in selected_ids  # overlapping glob excluded
    assert "m3" in selected_ids
    assert roster["required_skill_coverage"] == 1.0


def test_cells_and_facade_hygiene_invariants() -> None:
    targets = [FACADE_PATH, *sorted(CELLS_DIR.glob("*.py"))]
    assert len(targets) >= 5
    for path in targets:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path}"
        text = raw.decode("utf-8")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "datetime":
                assert all(alias.name != "UTC" for alias in node.names), f"datetime.UTC in {path}"
            if isinstance(node, ast.Attribute) and node.attr == "UTC":
                raise AssertionError(f"datetime.UTC usage in {path}")
        assert not re.search(r"\b(HARD_CAP_|MAX_WORKERS|MAX_TABS)\b", text), f"INVENTED_CAP in {path}"
