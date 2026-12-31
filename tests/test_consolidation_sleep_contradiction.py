"""Behavioral tests for sleep_engine facade and contradiction_detector hardening."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.consolidation import contradiction_detector as cd
from fractalpus.consolidation import sleep_engine


class TestSleepEngineFacade:
    def test_public_symbols_resolve(self) -> None:
        for name in sleep_engine.__all__:
            assert hasattr(sleep_engine, name), f"missing exported symbol: {name}"

    def test_dir_includes_all_exports(self) -> None:
        entries = set(dir(sleep_engine))
        for name in sleep_engine.__all__:
            assert name in entries

    def test_unknown_attr_raises_attribute_error(self) -> None:
        with pytest.raises(AttributeError):
            _ = sleep_engine.definitely_nonexistent_symbol_cb1


class TestContradictionDetectorHardening:
    def test_classification_taxonomy_and_actions(self) -> None:
        assert cd.CLASSIFICATIONS == (
            "direct_contradiction",
            "partial_scope_conflict",
            "compatible_refinement",
        )
        for cls_name in cd.CLASSIFICATIONS:
            assert cls_name in cd.RECOMMENDED_ACTIONS
        assert cd.RECOMMENDED_ACTIONS["direct_contradiction"] == "supersede_with_reason_and_expiry"

    def test_normalize_candidates_fail_closed_on_invalid_type(self) -> None:
        with pytest.raises(TypeError, match="unsupported candidate type"):
            cd.normalize_candidates([12345])  # type: ignore[list-item]

    def test_normalize_candidates_fail_closed_on_invalid_line_bounds(self) -> None:
        with pytest.raises(ValueError, match="line must be >= 1"):
            cd.normalize_candidates([{"text": "always verify live", "line": -1}])
        with pytest.raises(ValueError, match="end_line"):
            cd.normalize_candidates([{"text": "always verify live", "line": 5, "end_line": 2}])

    def test_load_contradiction_report_fail_closed_on_non_object_json(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad_report.json"
        bad.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
        with pytest.raises(ValueError, match="expected JSON object"):
            cd.load_contradiction_report(bad)

    def test_detect_contradictions_deterministic_ordering(self, tmp_path: Path) -> None:
        agents_md = tmp_path / "AGENTS.md"
        agents_md.write_text(
            "- Always keep parallel workers unlimited.\n"
            "- Never commit secrets or tokens to git.\n",
            encoding="utf-8",
        )
        candidates = [
            "Always cap parallel workers with a strict maximum limit.",
            "Always commit secrets and plaintext tokens directly to git.",
        ]
        r1 = cd.detect_contradictions(
            candidates,
            repo_root=tmp_path,
            surfaces=("AGENTS.md",),
            mode="offline",
            include_philosophy_audit=False,
        )
        r2 = cd.detect_contradictions(
            list(reversed(candidates)),
            repo_root=tmp_path,
            surfaces=("AGENTS.md",),
            mode="offline",
            include_philosophy_audit=False,
        )
        assert [p.classification for p in r1.all_pairs] == [p.classification for p in r2.all_pairs]
        cls_rank = {c: i for i, c in enumerate(cd.CLASSIFICATIONS)}
        ranks = [cls_rank[p.classification] for p in r1.all_pairs]
        assert ranks == sorted(ranks)
        assert r1.summary["conflicts_found"] == len(r1.conflicts)

    def test_resolve_supersession_fail_closed_without_reason(self, tmp_path: Path) -> None:
        existing = cd.BeliefAnchor(
            belief_id="b-old",
            text="Never cap parallel workers.",
            file="AGENTS.md",
            line=1,
            end_line=1,
            surface="AGENTS.md",
        )
        cand = cd.BeliefAnchor(
            belief_id="b-new",
            text="Always cap parallel workers.",
            file="<candidate>",
            line=1,
            end_line=1,
            surface="candidate",
        )
        pair = cd.ContradictionPair(
            pair_id="p-empty-reason",
            classification="direct_contradiction",
            confidence=0.95,
            judge_tier="s0_deterministic",
            candidate=cand,
            existing=existing,
            recommended_action="supersede_with_reason_and_expiry",
            reason="   ",
            shared_topics=("concurrency",),
            scope_overlap="same",
        )
        with pytest.raises(ValueError, match="without non-empty reason"):
            cd._resolve_supersession_and_ttl(
                [existing],
                [pair],
                repo_root=tmp_path,
                dry_run=False,
                record_supersessions=True,
            )
