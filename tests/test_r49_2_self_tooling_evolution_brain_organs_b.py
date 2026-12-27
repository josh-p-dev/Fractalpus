"""Behavioral tests for R49.2 runtime entrypoints:
- fractalpus.map_elites.update_archive_from_outcomes
- fractalpus.evolution.evolve_repo_strategies
- fractalpus.autophagy.score_organ_roi_from_ledger
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autophagy import score_organ_roi_from_ledger
from fractalpus.evolution import evolve_repo_strategies
from fractalpus.map_elites import update_archive_from_outcomes

MAP_ELITES_KEYS = {
    "organ",
    "inserted",
    "displaced",
    "total_elites",
    "archive_path",
    "top_elites",
    "tokens_saved_est",
    "ms_saved",
    "effective",
}

EVOLUTION_KEYS = {
    "organ",
    "evaluated",
    "promoted_strategies",
    "held_strategies",
    "reverted_strategies",
    "ledger_path",
    "tokens_saved_est",
    "ms_saved",
    "effective",
}

AUTOPHAGY_KEYS = {
    "organ",
    "observation_waves_seen",
    "eligible_for_pruning",
    "organ_scores",
    "compost_recommendations",
    "keep_organs",
    "tokens_saved_est",
    "ms_saved",
    "effective",
}


def _read_ledger(repo_root: Path) -> list[dict[str, Any]]:
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def _organ_events(rows: list[dict[str, Any]], capability_id: str) -> dict[str, list[dict[str, Any]]]:
    invoked = [r for r in rows if r.get("capability_id") == capability_id and r.get("state") == "invoked"]
    effective = [r for r in rows if r.get("capability_id") == capability_id and r.get("state") == "effective"]
    return {"invoked": invoked, "effective": effective}


# ---------------------------------------------------------------------------
# 1. map_elites.update_archive_from_outcomes
# ---------------------------------------------------------------------------


def test_map_elites_signature_and_return_keys(tmp_path: Path) -> None:
    sig = inspect.signature(update_archive_from_outcomes)
    assert {"repo_root", "outcomes", "execution_id", "emit_ledger"}.issubset(sig.parameters)
    assert sig.parameters["outcomes"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["execution_id"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["emit_ledger"].kind is inspect.Parameter.KEYWORD_ONLY

    result = update_archive_from_outcomes(tmp_path, outcomes=[], emit_ledger=False)
    assert MAP_ELITES_KEYS.issubset(result)
    assert result["organ"] == "map_elites"


def test_map_elites_ingest_outcomes_persists_archive_and_emits_ledger(tmp_path: Path) -> None:
    outcomes = [
        {
            "candidate_id": "strat-fast-batch",
            "payload_ref": "tools/batch_runner.py",
            "ok": True,
            "fitness": 0.92,
            "descriptor": {"speed": 0.9, "cost": 0.2, "simplicity": 0.8, "generality": 0.7},
            "tokens_saved_est": 1500,
            "ms_saved": 420.5,
            "generation": 1,
            "mutation_operator": "prompt_compress",
        },
        {
            "candidate_id": "strat-careful-verify",
            "payload_ref": "tools/verifier.py",
            "ok": True,
            "fitness": 0.85,
            "latency_ms": 250.0,
            "tokens_used": 400,
            "complexity": 3,
            "generality": 0.6,
            "tokens_saved_est": 500,
            "ms_saved": 79.5,
        },
    ]

    result = update_archive_from_outcomes(tmp_path, outcomes=outcomes, execution_id="wave-me-1")

    assert result["organ"] == "map_elites"
    assert result["inserted"] == 2
    assert result["displaced"] == 0
    assert result["total_elites"] == 2
    assert result["effective"] is True
    assert result["tokens_saved_est"] == 2000
    assert result["ms_saved"] == pytest.approx(500.0)
    assert len(result["top_elites"]) == 2

    archive_path = Path(result["archive_path"])
    assert archive_path == tmp_path / ".ops" / "map_elites_archive.json"
    assert archive_path.is_file()
    archive_data = json.loads(archive_path.read_text(encoding="utf-8"))
    assert isinstance(archive_data, dict)

    rows = _read_ledger(tmp_path)
    events = _organ_events(rows, "map_elites")
    assert len(events["invoked"]) == 1
    assert len(events["effective"]) == 1
    eff = events["effective"][-1]
    assert eff["kind"] == "organ"
    assert eff["provenance"] == "live"
    assert eff["execution_id"] == "wave-me-1"


def test_map_elites_displaces_lower_fitness_in_same_niche(tmp_path: Path) -> None:
    niche = {"speed": 0.5, "cost": 0.5, "simplicity": 0.5, "generality": 0.5}
    first = update_archive_from_outcomes(
        tmp_path,
        outcomes=[
            {
                "candidate_id": "incumbent-v1",
                "payload_ref": "tools/search.py",
                "ok": True,
                "fitness": 0.55,
                "descriptor": niche,
                "tokens_saved_est": 200,
                "ms_saved": 50.0,
            }
        ],
        execution_id="wave-disp-1",
    )
    assert first["inserted"] == 1
    assert first["displaced"] == 0

    second = update_archive_from_outcomes(
        tmp_path,
        outcomes=[
            {
                "candidate_id": "challenger-v2",
                "payload_ref": "tools/search_v2.py",
                "ok": True,
                "fitness": 0.95,
                "descriptor": niche,
                "tokens_saved_est": 900,
                "ms_saved": 180.0,
            }
        ],
        execution_id="wave-disp-2",
    )
    assert second["inserted"] == 1
    assert second["displaced"] >= 1
    assert second["total_elites"] == 1
    assert second["top_elites"][0]["candidate_id"] == "challenger-v2"


def test_map_elites_reads_default_jsonl_files_and_tolerates_malformed_lines(tmp_path: Path) -> None:
    outcomes_file = tmp_path / ".ops" / "octopus_tools" / "outcomes.jsonl"
    outcomes_file.parent.mkdir(parents=True, exist_ok=True)
    outcomes_file.write_text(
        "\n".join(
            [
                "{not valid json",
                json.dumps(["a", "list", "not", "a", "dict"]),
                json.dumps(
                    {
                        "candidate_id": "tool-outcome-1",
                        "tool": "grep_fast",
                        "ok": True,
                        "fitness": 0.88,
                        "descriptor": {"speed": 0.95, "cost": 0.1, "simplicity": 0.9, "generality": 0.6},
                        "tokens_saved_est": 600,
                        "ms_saved": 120.0,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    traces_file = tmp_path / ".ops" / "cognitive_traces.jsonl"
    traces_file.write_text(
        "\n".join(
            [
                "corrupt-trace-line",
                json.dumps(
                    {
                        "strategy_id": "trace-win-1",
                        "strategy": "parallel_read",
                        "success": True,
                        "score": 0.81,
                        "descriptor": {"speed": 0.2, "cost": 0.8, "simplicity": 0.2, "generality": 0.8},
                        "tokens_saved_est": 400,
                        "ms_saved": 80.0,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = update_archive_from_outcomes(tmp_path, outcomes=None, execution_id="wave-jsonl")

    assert result["inserted"] == 2
    assert result["total_elites"] == 2
    assert result["effective"] is True
    assert result["tokens_saved_est"] == 1000
    assert result["ms_saved"] == pytest.approx(200.0)


def test_map_elites_empty_repo_not_effective_no_effective_ledger_row(tmp_path: Path) -> None:
    result = update_archive_from_outcomes(tmp_path, execution_id="wave-empty-me")

    assert result["inserted"] == 0
    assert result["displaced"] == 0
    assert result["total_elites"] == 0
    assert result["effective"] is False

    events = _organ_events(_read_ledger(tmp_path), "map_elites")
    assert len(events["invoked"]) == 1
    assert len(events["effective"]) == 0


def test_map_elites_emit_ledger_false_suppresses_ledger(tmp_path: Path) -> None:
    update_archive_from_outcomes(
        tmp_path,
        outcomes=[{"candidate_id": "c1", "ok": True, "fitness": 0.8}],
        emit_ledger=False,
    )
    assert not (tmp_path / ".ops" / "capability_ledger.jsonl").exists()


def test_map_elites_replay_does_not_credit_the_same_insert_twice(tmp_path: Path) -> None:
    receipts = [{"candidate_id": "once", "fitness": 0.95, "tokens_saved_est": 51}]
    update_archive_from_outcomes(tmp_path, outcomes=receipts)
    replay = update_archive_from_outcomes(tmp_path, outcomes=receipts)

    assert replay["inserted"] == 0
    assert replay["effective"] is False
    events = _organ_events(_read_ledger(tmp_path), "map_elites")
    assert len(events["invoked"]) == 2
    assert len(events["effective"]) == 1
    assert events["effective"][0]["detail"]["tokens_saved_est"] == 51


# ---------------------------------------------------------------------------
# 2. evolution.evolve_repo_strategies
# ---------------------------------------------------------------------------


def test_evolution_signature_and_return_keys(tmp_path: Path) -> None:
    sig = inspect.signature(evolve_repo_strategies)
    assert {"repo_root", "outcomes", "elites", "execution_id", "emit_ledger"}.issubset(sig.parameters)
    assert sig.parameters["outcomes"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["elites"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["execution_id"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["emit_ledger"].kind is inspect.Parameter.KEYWORD_ONLY

    result = evolve_repo_strategies(tmp_path, outcomes=[], elites=[], emit_ledger=False)
    assert EVOLUTION_KEYS.issubset(result)
    assert result["organ"] == "evolution"


def test_evolution_reads_elites_from_map_elites_archive(tmp_path: Path) -> None:
    update_archive_from_outcomes(
        tmp_path,
        outcomes=[
            {
                "candidate_id": "elite-from-archive",
                "payload_ref": "fractalpus/tools/fast_index.py",
                "ok": True,
                "fitness": 0.91,
                "descriptor": {"speed": 0.85, "cost": 0.15, "simplicity": 0.8, "generality": 0.75},
                "tokens_saved_est": 1100,
                "ms_saved": 250.0,
            }
        ],
        execution_id="wave-arch-1",
    )

    result = evolve_repo_strategies(
        tmp_path,
        outcomes=[],
        elites=None,
        execution_id="wave-evo-from-arch",
    )

    assert result["evaluated"] == 1
    assert len(result["promoted_strategies"]) == 1
    assert result["effective"] is True
    assert Path(result["ledger_path"]) == tmp_path / ".ops" / "evolution_strategies.json"
    assert Path(result["ledger_path"]).is_file()


def test_evolution_promotes_high_e_value_and_holds_low_e_value(tmp_path: Path) -> None:
    candidates = [
        {
            "candidate_id": "strong-evalue",
            "target_path": "fractalpus/tools/planner_hint.py",
            "ok": True,
            "fitness": 0.88,
            "e_value": 25.0,
            "tokens_saved_est": 1200,
            "ms_saved": 300.0,
        },
        {
            "candidate_id": "weak-evalue",
            "target_path": "fractalpus/tools/cache_hint.py",
            "ok": True,
            "fitness": 0.82,
            "e_value": 5.0,
            "tokens_saved_est": 400,
            "ms_saved": 100.0,
        },
    ]

    update_archive_from_outcomes(tmp_path, outcomes=candidates, emit_ledger=False)
    result = evolve_repo_strategies(tmp_path, outcomes=candidates, execution_id="wave-eval-1")
    assert result["evaluated"] == 2

    promoted_ids = {s["candidate_id"] for s in result["promoted_strategies"]}
    held_ids = {s["candidate_id"] for s in result["held_strategies"]}
    assert "strong-evalue" in promoted_ids
    assert "weak-evalue" in held_ids
    assert result["reverted_strategies"] == []
    assert result["tokens_saved_est"] == 1200
    assert result["ms_saved"] == pytest.approx(300.0)
    assert result["effective"] is True

    persisted = json.loads(Path(result["ledger_path"]).read_text(encoding="utf-8"))
    assert isinstance(persisted, dict)

    events = _organ_events(_read_ledger(tmp_path), "evolution")
    assert len(events["invoked"]) == 1
    assert len(events["effective"]) == 1
    assert events["effective"][-1]["kind"] == "organ"
    assert events["effective"][-1]["provenance"] == "live"


@pytest.mark.parametrize("flag", ["immutable_rail", "mutates_immutable_rails"])
def test_evolution_archive_safety_survives_conflicting_live_duplicates(tmp_path: Path, flag: str) -> None:
    receipts = [
        {"candidate_id": "weak", "fitness": 1.0, "e_value": 3, "speed": 0.1},
        {"candidate_id": "unsafe", "fitness": 1.0, "e_value": 99, "speed": 0.4, flag: True,
         "tokens_saved_est": 800, "ms_saved": 300},
        {"candidate_id": "conflict", "fitness": 1.0, "e_value": 99, "speed": 0.7, flag: False,
         "metadata": {flag: True}, "tokens_saved_est": 900},
        {"candidate_id": "masked", "fitness": 1.0, "speed": 0.9,
         "payload_ref": "safe.py", "file_path": ".github/workflows/ci.yml"},
    ]
    archive = update_archive_from_outcomes(tmp_path, outcomes=receipts, emit_ledger=False)
    assert archive["inserted"] == 4
    copies = [
        {"candidate_id": item["candidate_id"], "fitness": 1.0, "e_value": 100,
         "tokens_saved_est": 700, "ms_saved": 250}
        for item in receipts
    ]
    for live in ([], copies, copies + receipts):
        result = evolve_repo_strategies(tmp_path, outcomes=live, emit_ledger=False)
        assert result["evaluated"] == 4
        assert result["promoted_strategies"] == []
        assert (result["tokens_saved_est"], result["ms_saved"]) == (0, 0)
        held, = result["held_strategies"]
        assert (held["candidate_id"], held["e_value"], held["reason"]) == (
            "weak", 3, "insufficient_e_value",
        )
        assert {row["candidate_id"] for row in result["reverted_strategies"]} == {
            "unsafe", "conflict", "masked",
        }


def test_anonymous_outcomes_have_one_identity_and_one_credit(tmp_path: Path) -> None:
    receipt = {"fitness": 0.96, "tokens_saved_est": 88, "ms_saved": 12}
    archive = update_archive_from_outcomes(tmp_path, outcomes=[receipt], emit_ledger=False)
    result = evolve_repo_strategies(tmp_path, outcomes=[receipt, receipt])
    assert result["evaluated"] == 1
    promoted, = result["promoted_strategies"]
    assert promoted["candidate_id"] == archive["top_elites"][0]["candidate_id"]
    assert (result["tokens_saved_est"], result["ms_saved"]) == (88, 12)


def test_invalid_evidence_never_falls_back_to_pareto(tmp_path: Path) -> None:
    receipt = {"candidate_id": "invalid", "fitness": 1.0, "e_value": "NaN"}
    update_archive_from_outcomes(tmp_path, outcomes=[receipt], emit_ledger=False)
    result = evolve_repo_strategies(tmp_path, outcomes=[])
    assert result["promoted_strategies"] == []
    held, = result["held_strategies"]
    assert held["reason"] == "invalid_e_value"


def test_evolution_promotes_pareto_nondominated_without_fabricating_e_value(tmp_path: Path) -> None:
    candidates = [
        {
            "candidate_id": "pareto-winner",
            "target_path": "fractalpus/tools/fast_path.py",
            "ok": True,
            "fitness": 0.9,
            "tokens_saved_est": 1000,
            "ms_saved": 250.0,
        },
        {
            "candidate_id": "pareto-dominated",
            "target_path": "fractalpus/tools/slow_path.py",
            "ok": True,
            "fitness": 0.6,
            "tokens_saved_est": 200,
            "ms_saved": 50.0,
        },
    ]

    update_archive_from_outcomes(tmp_path, outcomes=candidates, emit_ledger=False)
    result = evolve_repo_strategies(tmp_path, outcomes=candidates, execution_id="wave-pareto")
    assert result["evaluated"] == 2

    promoted = {s["candidate_id"]: s for s in result["promoted_strategies"]}
    held = {s["candidate_id"]: s for s in result["held_strategies"]}
    assert "pareto-winner" in promoted
    assert "pareto-dominated" in held
    assert promoted["pareto-winner"].get("e_value") is None


def test_evolution_fail_closed_immutable_rails_guard(tmp_path: Path) -> None:
    rail_file = tmp_path / "fractalpus" / "rsi" / "immutable_rails.py"
    rail_file.parent.mkdir(parents=True, exist_ok=True)
    original_content = "# immutable rail sentinel\n"
    rail_file.write_text(original_content, encoding="utf-8")

    candidates = [
        {
            "candidate_id": "attack-rails-path",
            "target_path": "fractalpus/rsi/immutable_rails.py",
            "ok": True,
            "fitness": 0.99,
            "e_value": 100.0,
            "tokens_saved_est": 99999,
            "ms_saved": 99999.0,
        },
        {
            "candidate_id": "attack-ci-workflow",
            "target_path": ".github/workflows/ci.yml",
            "ok": True,
            "fitness": 0.99,
            "e_value": 100.0,
        },
        {
            "candidate_id": "attack-mutates-flag",
            "target_path": "fractalpus/tools/harmless.py",
            "mutates_immutable_rails": True,
            "ok": True,
            "fitness": 0.99,
            "e_value": 100.0,
        },
    ]

    update_archive_from_outcomes(tmp_path, outcomes=candidates, emit_ledger=False)
    result = evolve_repo_strategies(tmp_path, outcomes=candidates, execution_id="wave-rails")
    assert result["evaluated"] == 3

    reverted_ids = {s["candidate_id"] for s in result["reverted_strategies"]}
    assert reverted_ids == {"attack-rails-path", "attack-ci-workflow", "attack-mutates-flag"}
    assert result["promoted_strategies"] == []
    assert rail_file.read_text(encoding="utf-8") == original_content
    assert not (tmp_path / ".github" / "workflows" / "ci.yml").exists()
    assert result["effective"] is True


def test_evolution_empty_repo_not_effective_no_effective_ledger_row(tmp_path: Path) -> None:
    result = evolve_repo_strategies(tmp_path, execution_id="wave-empty-evo")

    assert result["evaluated"] == 0
    assert result["effective"] is False

    events = _organ_events(_read_ledger(tmp_path), "evolution")
    assert len(events["invoked"]) == 1
    assert len(events["effective"]) == 0


# ---------------------------------------------------------------------------
# 3. autophagy.score_organ_roi_from_ledger
# ---------------------------------------------------------------------------


def test_autophagy_signature_and_return_keys(tmp_path: Path) -> None:
    sig = inspect.signature(score_organ_roi_from_ledger)
    assert {"repo_root", "min_observation_waves", "execution_id", "emit_ledger"}.issubset(sig.parameters)
    assert sig.parameters["min_observation_waves"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["execution_id"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["emit_ledger"].kind is inspect.Parameter.KEYWORD_ONLY

    result = score_organ_roi_from_ledger(tmp_path, emit_ledger=False)
    assert AUTOPHAGY_KEYS.issubset(result)
    assert result["organ"] == "autophagy"


def test_autophagy_empty_ledger_not_eligible_and_not_effective(tmp_path: Path) -> None:
    result = score_organ_roi_from_ledger(tmp_path, min_observation_waves=1, execution_id="wave-empty-auto")

    assert result["observation_waves_seen"] == 0
    assert result["eligible_for_pruning"] is False
    assert result["compost_recommendations"] == []
    assert result["keep_organs"] == []
    assert result["effective"] is False

    events = _organ_events(_read_ledger(tmp_path), "autophagy")
    assert len(events["invoked"]) == 1
    assert len(events["effective"]) == 0


def test_autophagy_insufficient_observation_waves_blocks_pruning(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "execution_id": "wave-1",
                "capability_id": "zero_roi_organ",
                "kind": "organ",
                "state": "invoked",
                "detail": {"tokens_saved_est": 0, "ms_saved": 0.0},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = score_organ_roi_from_ledger(tmp_path, min_observation_waves=2, execution_id="wave-check")

    assert result["observation_waves_seen"] == 1
    assert result["eligible_for_pruning"] is False
    assert result["compost_recommendations"] == []
    assert "zero_roi_organ" in result["organ_scores"]


def test_autophagy_honest_compost_and_savings_aggregation_and_read_before_emit(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    seed_rows = [
        "{corrupt line ignored",
        json.dumps(
            {
                "schema_version": "1.0",
                "execution_id": "wave-1",
                "capability_id": "organ_detail_roi",
                "kind": "organ",
                "state": "invoked",
                "detail": {},
            }
        ),
        json.dumps(
            {
                "schema_version": "1.0",
                "execution_id": "wave-1",
                "capability_id": "organ_detail_roi",
                "kind": "organ",
                "state": "effective",
                "provenance": "live",
                "detail": {"tokens_saved_est": 1200, "saved_ms": 350.5},
            }
        ),
        json.dumps(
            {
                "schema_version": "1.0",
                "execution_id": "wave-2",
                "capability_id": "organ_toplevel_roi",
                "kind": "organ",
                "state": "invoked",
            }
        ),
        json.dumps(
            {
                "schema_version": "1.0",
                "execution_id": "wave-2",
                "capability_id": "organ_toplevel_roi",
                "kind": "organ",
                "state": "effective",
                "provenance": "live",
                "tokens_saved_est": 800,
                "saved_ms": 149.5,
            }
        ),
        json.dumps(
            {
                "schema_version": "1.0",
                "execution_id": "wave-1",
                "capability_id": "organ_dead_weight",
                "kind": "organ",
                "state": "invoked",
                "detail": {"tokens_saved_est": 0, "ms_saved": 0.0},
            }
        ),
        json.dumps(
            {
                "schema_version": "1.0",
                "execution_id": "wave-2",
                "capability_id": "organ_dead_weight",
                "kind": "organ",
                "state": "invoked",
                "detail": {"tokens_saved_est": 0, "ms_saved": 0.0},
            }
        ),
        json.dumps(
            {
                "schema_version": "1.0",
                "execution_id": "wave-2",
                "capability_id": "organ_dead_weight",
                "kind": "organ",
                "state": "invoked",
                "detail": {
                    "tokens_saved_est": 0,
                    "ms_saved": 0.0,
                    "comparative_evaluation": {
                        "evaluated": True,
                        "redundant": True,
                        "marginal_utility": -0.25,
                    },
                },
            }
        ),
    ]
    ledger.write_text("\n".join(seed_rows) + "\n", encoding="utf-8")

    result = score_organ_roi_from_ledger(tmp_path, min_observation_waves=2, execution_id="wave-audit")

    assert result["observation_waves_seen"] == 2
    assert result["eligible_for_pruning"] is True
    assert result["effective"] is True
    assert result["tokens_saved_est"] == 2000
    assert result["ms_saved"] == pytest.approx(500.0)

    # Read-before-emit invariant: autophagy must not score itself on first run
    assert "autophagy" not in result["organ_scores"]

    compost_ids = {rec["capability_id"] for rec in result["compost_recommendations"]}
    assert "organ_dead_weight" in compost_ids
    for rec in result["compost_recommendations"]:
        assert rec.get("read_only") is True

    assert "organ_detail_roi" in result["keep_organs"]
    assert "organ_toplevel_roi" in result["keep_organs"]
    assert "organ_dead_weight" not in result["keep_organs"]

    # After returning, autophagy's own invoked + effective rows are appended
    # Parse only valid rows manually since seed contains one corrupt line
    valid_after: list[dict[str, Any]] = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            valid_after.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    events = _organ_events(valid_after, "autophagy")
    assert len(events["invoked"]) == 1
    assert len(events["effective"]) == 1
    assert events["effective"][-1]["kind"] == "organ"
    assert events["effective"][-1]["execution_id"] == "wave-audit"


# ---------------------------------------------------------------------------
# 4. End-to-end 3-organ chain
# ---------------------------------------------------------------------------


def test_end_to_end_three_organ_chain_same_wave(tmp_path: Path) -> None:
    wave_id = "wave-e2e-1"

    me_res = update_archive_from_outcomes(
        tmp_path,
        outcomes=[
            {
                "candidate_id": "e2e-elite-1",
                "payload_ref": "fractalpus/tools/e2e_helper.py",
                "ok": True,
                "fitness": 0.93,
                "e_value": 30.0,
                "descriptor": {"speed": 0.9, "cost": 0.1, "simplicity": 0.85, "generality": 0.75},
                "tokens_saved_est": 1000,
                "ms_saved": 250.0,
            }
        ],
        execution_id=wave_id,
    )
    assert me_res["effective"] is True
    assert (tmp_path / ".ops" / "map_elites_archive.json").is_file()

    evo_res = evolve_repo_strategies(
        tmp_path,
        outcomes=[],
        elites=None,
        execution_id=wave_id,
    )
    assert evo_res["effective"] is True
    assert (tmp_path / ".ops" / "evolution_strategies.json").is_file()

    auto_res = score_organ_roi_from_ledger(
        tmp_path,
        min_observation_waves=1,
        execution_id=wave_id,
    )
    assert auto_res["effective"] is True
    assert auto_res["eligible_for_pruning"] is True
    assert "map_elites" in auto_res["keep_organs"]
    assert "evolution" in auto_res["keep_organs"]
    assert "autophagy" not in auto_res["organ_scores"]

    rows = _read_ledger(tmp_path)
    for organ in ("map_elites", "evolution", "autophagy"):
        events = _organ_events(rows, organ)
        assert len(events["invoked"]) == 1, f"missing invoked event for {organ}"
        assert len(events["effective"]) == 1, f"missing effective event for {organ}"
