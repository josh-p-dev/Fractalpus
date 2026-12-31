"""Behavioral edge tests for squads catalog and personality chemistry fail-closed guards."""

from __future__ import annotations

import math
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.squads import catalog
from fractalpus.squads import personality_chemistry as pc


class TestCatalogFailClosedEdges:
    def test_list_speciated_squads_returns_valid_entries(self) -> None:
        squads = catalog.list_speciated_squads()
        assert len(squads) >= 20
        assert all(entry["firewall_allowed"] is True for entry in squads)
        assert all(isinstance(entry["squad_id"], str) and entry["squad_id"] for entry in squads)

    def test_score_catalog_with_s0_rejects_nan_and_inf(self) -> None:
        for bad_score in (math.nan, math.inf, -math.inf):
            fake_resp = {"ok": True, "best_squad_id": "python-backend-squad", "best_score": bad_score}
            with (
                patch.object(catalog, "_invoke_squad_spec_s0", return_value=fake_resp),
                pytest.raises(ValueError, match="non-finite best_score"),
            ):
                catalog.score_catalog_with_s0(
                    extensions={".py"},
                    filenames=set(),
                    path_tokens=set(),
                    title_tokens={"python"},
                    epic_tokens=set(),
                    stack_tokens={"python"},
                    task_family_norm="backend",
                )

    def test_score_catalog_with_s0_rejects_non_numeric_and_bool(self) -> None:
        for bad_score in ("not-a-number", True, False, None):
            fake_resp = {"ok": True, "best_squad_id": "python-backend-squad", "best_score": bad_score}
            with (
                patch.object(catalog, "_invoke_squad_spec_s0", return_value=fake_resp),
                pytest.raises(ValueError, match="non-numeric best_score"),
            ):
                catalog.score_catalog_with_s0(
                    extensions={".py"},
                    filenames=set(),
                    path_tokens=set(),
                    title_tokens={"python"},
                    epic_tokens=set(),
                    stack_tokens={"python"},
                    task_family_norm="backend",
                )

    def test_score_catalog_with_s0_fallback_on_none(self) -> None:
        with patch.object(catalog, "_invoke_squad_spec_s0", return_value=None):
            squad_id, score, backend = catalog.score_catalog_with_s0(
                extensions={".py"},
                filenames=set(),
                path_tokens={"backend"},
                title_tokens={"fastapi"},
                epic_tokens=set(),
                stack_tokens={"python"},
                task_family_norm="backend",
            )
        assert backend == "python_fallback"
        assert squad_id == "python-backend-squad"
        assert math.isfinite(score) and score > 0.0

    def test_match_lane_rejects_non_finite_score_from_s0(self, tmp_path: Path) -> None:
        fake_resp = {"ok": True, "best_squad_id": "python-backend-squad", "best_score": math.inf}
        with (
            patch.object(catalog, "_invoke_squad_spec_s0", return_value=fake_resp),
            pytest.raises(ValueError, match="non-finite best_score"),
        ):
            catalog.match_lane_to_speciated_squad(
                tmp_path,
                lane_title="Python API edge case",
                lane_files=("src/app.py",),
            )


class TestPersonalityChemistryFailClosedEdges:
    def test_bai_eliminator_rejects_non_finite_params(self) -> None:
        for param, value in (
            ("sigma", math.nan),
            ("sigma", math.inf),
            ("rho", math.nan),
            ("alpha", math.inf),
            ("epsilon", math.nan),
        ):
            with pytest.raises(ValueError, match=f"{param} must be finite"):
                pc.AdaptiveBAIRacingEliminator(["a", "b"], **{param: value})

    def test_bai_eliminator_rejects_out_of_domain_params(self) -> None:
        with pytest.raises(ValueError, match="sigma must be > 0"):
            pc.AdaptiveBAIRacingEliminator(["a", "b"], sigma=0.0)
        with pytest.raises(ValueError, match="rho must be > 0"):
            pc.AdaptiveBAIRacingEliminator(["a", "b"], rho=-1.0)
        with pytest.raises(ValueError, match="alpha must be in"):
            pc.AdaptiveBAIRacingEliminator(["a", "b"], alpha=1.0)
        with pytest.raises(ValueError, match="epsilon must be >= 0"):
            pc.AdaptiveBAIRacingEliminator(["a", "b"], epsilon=-0.1)

    def test_bai_eliminator_rejects_bool_params_and_non_finite_scores(self) -> None:
        with pytest.raises(TypeError, match="sigma must be a real number"):
            pc.AdaptiveBAIRacingEliminator(["a", "b"], sigma=True)  # type: ignore[arg-type]

        elim = pc.AdaptiveBAIRacingEliminator(["a", "b"])
        with pytest.raises(ValueError, match="score must be finite"):
            elim.record("a", math.nan)
        with pytest.raises(ValueError, match="score must be finite"):
            elim.record("a", math.inf)

    def test_render_chemistry_overlay_rejects_invalid_max_chars(self) -> None:
        with pytest.raises(TypeError, match="max_chars must be an int"):
            pc.render_chemistry_overlay("polyglot-swe-squad", max_chars=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="max_chars must be >= 1"):
            pc.render_chemistry_overlay("polyglot-swe-squad", max_chars=0)
        with pytest.raises(ValueError, match="max_chars must be >= 1"):
            pc.render_chemistry_overlay("polyglot-swe-squad", max_chars=-10)

    def test_load_personas_from_jsonl_rejects_non_object_line(self, tmp_path: Path) -> None:
        store = tmp_path / "personas.jsonl"
        store.write_text('["not", "an", "object"]\n', encoding="utf-8")
        with pytest.raises(TypeError, match="expected JSON object"):
            pc.load_personas_from_jsonl(store_path=store)

    def test_run_dyadic_synthesis_rejects_bool_and_zero_rounds(self) -> None:
        def echo(sys_p: str, usr_p: str) -> str:
            return "ok"

        with pytest.raises(TypeError, match="rounds must be an int"):
            pc.run_dyadic_antagonistic_synthesis("task", echo, rounds=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="rounds must be >= 1"):
            pc.run_dyadic_antagonistic_synthesis("task", echo, rounds=0)

    def test_normal_mixture_confidence_radius_edges(self) -> None:
        radius = pc.normal_mixture_confidence_radius(10)
        assert math.isfinite(radius) and radius > 0.0
        with pytest.raises(ValueError, match="sigma must be finite"):
            pc.normal_mixture_confidence_radius(10, sigma=math.nan)
        with pytest.raises(TypeError, match="n must be an int"):
            pc.normal_mixture_confidence_radius(True)  # type: ignore[arg-type]
