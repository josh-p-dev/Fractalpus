from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.portal_composer_cells.combos import (
    _apply_combo_evaluator_result,
    _goal_to_text,
    _score_combo_structural,
    propose_portal_combos,
)
from fractalpus.portal_composer_cells.discovery import discover_live_organs
from fractalpus.portal_composer_cells.models import OrganGraph


def _minimal_graph(stacks: Any = None, organ_ids: tuple[str, ...] = ("hosted_jev", "smartscripts_cerebellum", "ghost_hands_browser", "ghost_hands_desktop")) -> dict[str, Any]:
    organs = {
        oid: {
            "organ_id": oid,
            "display_name": oid,
            "category": "test",
            "status": "actuated",
            "available": True,
            "actuated": True,
            "receipt_count": 1,
        }
        for oid in organ_ids
    }
    return {
        "schema_version": "1.0",
        "generated_utc": "2026-12-31T00:00:00Z",
        "repo_name": "edge-test-repo",
        "repo_profile": {"stacks": stacks},
        "organs": organs,
    }


class TestGoalToText:
    def test_handles_str_mapping_unserializable_and_none(self) -> None:
        assert _goal_to_text("  ship release  ") == "ship release"
        assert _goal_to_text({"b": 2, "a": 1}) == '{"a": 1, "b": 2}'

        unserializable = {"fn": object()}
        result = _goal_to_text(unserializable)
        assert isinstance(result, str)
        assert "fn" in result

        assert _goal_to_text(None) == ""  # type: ignore[arg-type]


class TestScoreComboStructural:
    def test_ignores_non_string_keywords_safely(self) -> None:
        score, rationale = _score_combo_structural(
            organs=("hosted_jev", "smartscripts_cerebellum"),
            live_organs=("hosted_jev",),
            actuated_organs=(),
            domain_fit=("python",),
            keywords=("ship", None, 123, ["bad"], "release"),  # type: ignore[arg-type]
            repo_stacks={"python"},
            goal_lower="ship the release now",
        )
        assert 0.05 <= score <= 0.99
        assert math.isfinite(score)
        assert "2 goal signal(s)" in rationale


class TestProposePortalCombosEdges:
    @pytest.mark.parametrize("malformed_stacks", ["python", 42, None])
    def test_malformed_repo_profile_stacks_does_not_crash_or_split_string(
        self, malformed_stacks: Any
    ) -> None:
        gd = _minimal_graph(stacks=malformed_stacks)
        combos = propose_portal_combos(gd, goal_context="automate browser workflows")
        assert isinstance(combos, list)
        assert len(combos) > 0
        for combo in combos:
            assert math.isfinite(combo.synergy_score)
            assert "stack fit:" not in combo.rationale


class TestApplyComboEvaluatorResultEdges:
    def test_rejects_nan_inf_neg_inf_and_bool_scores(self) -> None:
        gd = _minimal_graph()
        base = propose_portal_combos(gd, goal_context="test")
        assert base
        target = base[0]
        old_score = target.synergy_score

        for bad_score in (float("nan"), float("inf"), float("-inf"), True, False):
            # Ranking entry preserves old score.
            updated = _apply_combo_evaluator_result(
                base,
                {"rankings": [{"combo_id": target.combo_id, "synergy_score": bad_score}]},
                gd,
            )
            by_id = {c.combo_id: c for c in updated}
            assert by_id[target.combo_id].synergy_score == old_score

            # Novel combo defaults to 0.75.
            updated_novel = _apply_combo_evaluator_result(
                base,
                {
                    "novel_combos": [
                        {
                            "combo_id": "novel-edge",
                            "title": "Novel Edge",
                            "organs": ["hosted_jev", "smartscripts_cerebellum"],
                            "synergy_score": bad_score,
                        }
                    ]
                },
                gd,
            )
            novel_by_id = {c.combo_id: c for c in updated_novel}
            assert novel_by_id["novel-edge"].synergy_score == 0.75

    def test_ignores_non_string_organ_ids_and_malformed_payloads(self) -> None:
        gd = _minimal_graph()
        base = propose_portal_combos(gd, goal_context="test")

        # Non-list / non-mapping payloads leave base unchanged.
        for bad_payload in ("bad", 123, None, True):
            assert _apply_combo_evaluator_result(base, bad_payload, gd) == base

        # Non-mapping entries in list or mapping sections are ignored.
        result = _apply_combo_evaluator_result(
            base,
            {
                "rankings": ["not-a-mapping", None, 42],
                "novel_combos": [
                    "not-a-mapping",
                    None,
                    {
                        "combo_id": "novel-non-str-organs",
                        "title": "Bad Organs",
                        "organs": [None, 123, "hosted_jev"],
                    },
                    {
                        "combo_id": "novel-mixed-organs",
                        "title": "Mixed Organs",
                        "organs": [None, 123, "hosted_jev", "smartscripts_cerebellum"],
                    },
                ],
            },
            gd,
        )
        by_id = {c.combo_id: c for c in result}
        assert "novel-non-str-organs" not in by_id
        assert "novel-mixed-organs" in by_id
        assert by_id["novel-mixed-organs"].organs == ("hosted_jev", "smartscripts_cerebellum")


class TestDiscoverLiveOrgansEdges:
    def test_empty_repo_returns_organ_graph(self, tmp_path: Path) -> None:
        graph = discover_live_organs(
            repo_root=tmp_path,
            ops_dir=tmp_path / ".ops",
            now_utc=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
        )
        assert isinstance(graph, OrganGraph)
        assert len(graph.organs) > 0
        assert graph.summary["total_organs"] == len(graph.organs)

    @pytest.mark.parametrize(
        "bad_stale_hours",
        [float("nan"), float("inf"), float("-inf"), True, -5.0, "bad"],
    )
    def test_handles_invalid_stale_hours_without_crashing(
        self, tmp_path: Path, bad_stale_hours: Any
    ) -> None:
        graph = discover_live_organs(
            repo_root=tmp_path,
            ops_dir=tmp_path / ".ops",
            stale_hours=bad_stale_hours,
            now_utc=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
        )
        assert isinstance(graph, OrganGraph)
        assert len(graph.organs) > 0

    def test_handles_corrupt_probe_and_jev_receipts_without_poisoning_cost(
        self, tmp_path: Path
    ) -> None:
        ops = tmp_path / ".ops"
        ops.mkdir(parents=True, exist_ok=True)
        (ops / "ghost_hands_probe.json").write_text("[1, 2, 3]\n", encoding="utf-8")

        receipts_lines = [
            json.dumps([1, 2, 3]),
            json.dumps({"status": "ok", "cost_usd_est": float("nan")}),
            json.dumps({"status": "ok", "cost_usd_est": float("inf")}),
            json.dumps({"status": "ok", "cost_usd_est": True}),
            json.dumps({"status": "ok", "cost_usd_est": 0.25}),
            "{not-valid-json",
        ]
        (ops / "jev_receipts.jsonl").write_text(
            "\n".join(receipts_lines) + "\n", encoding="utf-8"
        )

        graph = discover_live_organs(
            repo_root=tmp_path,
            ops_dir=ops,
            now_utc=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
        )
        jev = graph.organs["hosted_jev"]
        assert jev.cost_usd_est == 0.25
        assert math.isfinite(jev.cost_usd_est)
