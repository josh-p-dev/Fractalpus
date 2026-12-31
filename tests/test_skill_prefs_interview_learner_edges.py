"""Fail-closed edge tests for emergent_interview and preference_learner."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.skill_prefs.emergent_interview import (
    InterviewQuestion,
    ProjectContext,
    _apply_learned_preferences_to_questions,
    _build_followup_round,
    _extract_scars_from_json,
    build_parameterized_execution_spec,
    generate_emergent_interview,
    render_ask_question_payload,
)
from fractalpus.skill_prefs.preference_learner import (
    get_learned_preferences,
    get_recommended_choice,
    learn_from_answers,
    record_skill_preference,
    resolve_canonical_skill_name,
)


def _make_context(name: str = "demo-repo") -> ProjectContext:
    return ProjectContext(repo_name=name, languages=["Python"], active_gear="standard")


def test_resolve_canonical_skill_name_non_string() -> None:
    assert resolve_canonical_skill_name(None) == ""  # type: ignore[arg-type]
    assert resolve_canonical_skill_name(123) == ""  # type: ignore[arg-type]


def test_record_skill_preference_rejects_bad_inputs(tmp_path: Path) -> None:
    g_path = tmp_path / "global_prefs.json"

    with pytest.raises(ValueError):
        record_skill_preference("", "depth", "deep", scope="global", global_path=g_path)
    with pytest.raises(ValueError):
        record_skill_preference("   ", "depth", "deep", scope="global", global_path=g_path)
    with pytest.raises(ValueError):
        record_skill_preference(None, "depth", "deep", scope="global", global_path=g_path)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        record_skill_preference("plan", 42, "deep", scope="global", global_path=g_path)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        record_skill_preference("plan", "   ", "deep", scope="global", global_path=g_path)
    with pytest.raises(ValueError):
        record_skill_preference("plan", "depth", "   ", scope="global", global_path=g_path)
    with pytest.raises(ValueError):
        record_skill_preference("plan", "weight", float("nan"), scope="global", global_path=g_path)
    with pytest.raises(ValueError):
        record_skill_preference("plan", "weight", float("inf"), scope="global", global_path=g_path)
    with pytest.raises(ValueError):
        record_skill_preference("plan", "weight", [math.inf], scope="global", global_path=g_path)
    with pytest.raises(TypeError):
        record_skill_preference("plan", "depth", {"a": 1}, scope="global", global_path=g_path)
    with pytest.raises(TypeError):
        record_skill_preference("plan", "depth", [["nested"]], scope="global", global_path=g_path)


def test_learn_from_answers_fail_closed_and_skips_empty(tmp_path: Path) -> None:
    g_path = tmp_path / "global_prefs.json"

    with pytest.raises(ValueError):
        learn_from_answers("", {"depth": "deep"}, scope="global", global_path=g_path)
    with pytest.raises(TypeError):
        learn_from_answers("plan", ["not", "a", "dict"], scope="global", global_path=g_path)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        learn_from_answers("plan", {"weight": float("-inf")}, scope="global", global_path=g_path)

    res = learn_from_answers(
        "plan",
        {
            123: "ignored",  # type: ignore[dict-item]
            "": "ignored",
            "empty_str": "   ",
            "none_val": None,
            "empty_list": [],
            "depth": "(Recommended) deep — Full pass",
        },
        scope="global",
        global_path=g_path,
    )
    assert res["recorded_keys"] == ["depth"]
    assert res["learned_prefs"]["depth"]["top_choice"] == "deep"


def test_preference_learner_handles_malformed_counts_and_types(tmp_path: Path) -> None:
    g_path = tmp_path / "global_prefs.json"
    g_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "skills": {
                    "plan": {
                        "learned_prefs": {
                            "depth": {
                                "choices": {
                                    "bad_str": {"count": "not-an-int", "last_used_utc": "2026-01-01T00:00:00Z"},
                                    "bad_bool": {"count": True, "last_used_utc": "2026-01-01T00:00:00Z"},
                                    "bad_neg": {"count": -5, "last_used_utc": "2026-01-01T00:00:00Z"},
                                    "bad_meta": "oops",
                                    "  ": {"count": 10, "last_used_utc": "2026-01-01T00:00:00Z"},
                                    "deep": {"count": 2, "last_used_utc": 999},
                                }
                            },
                            "broken_entry": "not-a-dict",
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    prefs = get_learned_preferences("plan", global_path=g_path)
    assert prefs["depth"]["value"] == "deep"
    assert prefs["depth"]["count"] == 2
    assert prefs["depth"]["total_observations"] == 2
    assert prefs["depth"]["last_used_utc"] == ""
    assert "broken_entry" not in prefs

    assert get_recommended_choice(None, "depth", global_path=g_path) is None  # type: ignore[arg-type]
    assert get_recommended_choice("plan", None, global_path=g_path) is None  # type: ignore[arg-type]
    assert get_learned_preferences("   ", global_path=g_path) == {}

    # Recording a new observation on top of malformed data should succeed cleanly.
    updated = record_skill_preference("plan", "depth", "deep", scope="global", global_path=g_path)
    assert updated["count"] == 3


def test_emergent_interview_fail_closed_inputs() -> None:
    ctx = _make_context()

    with pytest.raises(ValueError):
        generate_emergent_interview("", ctx)
    with pytest.raises(TypeError):
        generate_emergent_interview("plan", "not-a-context")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        generate_emergent_interview("plan", ctx, prior_answers="not-a-dict")  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        build_parameterized_execution_spec("", ctx, {})
    with pytest.raises(TypeError):
        build_parameterized_execution_spec("plan", "not-a-context", {})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        build_parameterized_execution_spec("plan", ctx, ["bad"])  # type: ignore[arg-type]

    with pytest.raises(TypeError):
        render_ask_question_payload("bad")  # type: ignore[arg-type]


def test_emergent_interview_non_finite_and_malformed_prefs() -> None:
    ctx = _make_context()
    spec = build_parameterized_execution_spec(
        "plan",
        ctx,
        {
            "depth": float("nan"),
            "focus_areas": [None, float("inf"), "quality_gates — Checks"],
        },
    )
    assert spec["depth"] == "standard"
    assert spec["focus_areas"] == ["quality_gates"]

    q = InterviewQuestion(
        key="depth",
        question="Depth?",
        options=["(Recommended) standard — Balanced", "deep — Full"],
    )
    assert _apply_learned_preferences_to_questions([q], "bad") == [q]  # type: ignore[arg-type]

    promoted = _apply_learned_preferences_to_questions(
        [q],
        {
            "depth": {
                "value": "deep",
                "count": "bad",
                "total_observations": float("nan"),
                "source": "repo",
            }
        },
    )
    assert promoted[0].options[0].startswith("(Recommended) deep")
    assert "1/1 uses)" in promoted[0].rationale

    followup = _build_followup_round(
        "plan",
        ctx,
        {"focus_areas": [None, 42, "scars_and_friction"]},
    )
    assert followup is not None
    assert any(item.key == "friction_window" for item in followup.questions)


def test_extract_scars_from_json_ignores_bool_count(tmp_path: Path) -> None:
    scar_file = tmp_path / "scars.json"
    scar_file.write_text(json.dumps({"count": True, "scars": []}), encoding="utf-8")
    count, titles = _extract_scars_from_json(scar_file)
    assert count == 0
    assert titles == []
