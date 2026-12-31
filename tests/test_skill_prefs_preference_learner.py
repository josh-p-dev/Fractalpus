"""Tests for adaptive user preference learner and emergent interview wiring."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.skill_prefs.emergent_interview import (
    ProjectContext,
    build_parameterized_execution_spec,
    generate_emergent_interview,
)
from fractalpus.skill_prefs.preference_learner import (
    CANONICAL_SKILL_ALIASES,
    CANONICAL_SKILL_NAMES,
    get_learned_preferences,
    get_recommended_choice,
    learn_from_answers,
    record_skill_preference,
    resolve_canonical_skill_name,
)
from fractalpus.skill_prefs.store import SecretValueError


def _make_context(**overrides: object) -> ProjectContext:
    defaults: dict[str, object] = {
        "repo_name": "demo-repo",
        "languages": ["Python"],
        "fractalpus_version": "0.10.0",
        "scar_count": 1,
        "scar_titles": ["timeout_guard"],
        "friction_events_count": 2,
        "smartscripts_count": 0,
        "shift_handoffs_count": 0,
        "active_gear": "standard",
        "autonomy_profile": "balanced",
        "recent_commit_count": 5,
        "active_branch": "main",
        "is_greenfield": False,
        "has_remote": True,
        "has_ops_config": True,
    }
    defaults.update(overrides)
    return ProjectContext(**defaults)  # type: ignore[arg-type]


def test_canonical_skill_alias_normalization() -> None:
    expected_aliases = {
        "status": "swarm-status",
        "/status": "swarm-status",
        "upgrade": "update",
        "init-org": "setup",
        "setup-keys": "setup",
        "model-gearing": "setup",
        "model_gearing": "setup",
        "brainstorm": "plan",
        "mega-plan": "plan",
        "recover-intent": "plan",
        "pp": "prompts",
        "pcp": "prompts",
        "fractalpus-feedback": "feedback",
        "submit-feedback": "feedback",
    }
    for raw, canonical in expected_aliases.items():
        assert resolve_canonical_skill_name(raw) == canonical

    for alias, target in CANONICAL_SKILL_ALIASES.items():
        assert resolve_canonical_skill_name(alias) == target

    preserved = {
        "fractalpus",
        "megaswarm",
        "ambitionmaxx",
        "anti-monkey-paw",
        "exorcise",
        "ghost-hands",
        "swarm-status",
        "update",
        "setup",
        "plan",
        "prompts",
        "feedback",
        "podcast",
        "guide",
        "smartscripts",
        "ship",
    }
    assert preserved.issubset(CANONICAL_SKILL_NAMES)
    for name in preserved:
        assert resolve_canonical_skill_name(name) == name


def test_record_and_learn_frequency_atomic_utf8_lf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global_file = tmp_path / "global.json"
    monkeypatch.setenv("FRACTALPUS_SKILL_PREFS_GLOBAL", str(global_file))
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    # Record via legacy alias -> stored under canonical 'plan'
    r1 = record_skill_preference(
        "brainstorm",
        "depth",
        "quick — Fast summary only",
        scope="repo",
        repo_root=repo_root,
    )
    assert r1["skill"] == "plan"
    assert r1["value"] == "quick"
    assert r1["count"] == 1

    # Repeated choices for 'deep' outweigh 'quick'
    record_skill_preference("mega-plan", "depth", "deep", scope="repo", repo_root=repo_root)
    r3 = record_skill_preference("plan", "depth", "(Recommended) deep — Full", scope="repo", repo_root=repo_root)
    assert r3["value"] == "deep"
    assert r3["count"] == 2
    assert r3["total_observations"] == 3
    assert r3["confidence"] == round(2 / 3, 3)

    # Batch learn from answers preserves existing learned_prefs
    batch = learn_from_answers(
        "plan",
        {"gearing": "swarm — Parallel lanes", "style": "concise", "empty": None},
        scope="repo",
        repo_root=repo_root,
    )
    assert set(batch["recorded_keys"]) == {"gearing", "style"}

    prefs_path = repo_root / ".ops" / "skill_prefs.json"
    raw_bytes = prefs_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw_bytes

    doc = json.loads(raw_bytes.decode("utf-8"))
    assert doc["schema_version"] == "1.0"
    assert "plan" in doc["skills"]
    assert "config" in doc["skills"]["plan"]
    assert doc["skills"]["plan"]["learned_prefs"]["depth"]["top_choice"] == "deep"


def test_repo_over_global_precedence_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global_file = tmp_path / "global.json"
    monkeypatch.setenv("FRACTALPUS_SKILL_PREFS_GLOBAL", str(global_file))
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    record_skill_preference("status", "depth", "quick", scope="global")
    record_skill_preference("status", "gearing", "focused", scope="global")
    record_skill_preference("swarm-status", "depth", "deep", scope="repo", repo_root=repo_root)

    learned = get_learned_preferences("status", repo_root=repo_root)
    assert learned["depth"]["value"] == "deep"
    assert learned["depth"]["source"] == "repo"
    assert learned["gearing"]["value"] == "focused"
    assert learned["gearing"]["source"] == "global"

    rec_depth = get_recommended_choice("swarm-status", "depth", repo_root=repo_root)
    assert rec_depth is not None
    assert rec_depth["value"] == "deep"
    assert rec_depth["source"] == "repo"


def test_secret_rejection_wall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global_file = tmp_path / "global.json"
    monkeypatch.setenv("FRACTALPUS_SKILL_PREFS_GLOBAL", str(global_file))
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    fake_token = "sk-" + "abcdefghijklmnop123456"
    with pytest.raises(SecretValueError):
        record_skill_preference(
            "setup",
            "notes",
            fake_token,
            scope="repo",
            repo_root=repo_root,
        )

    with pytest.raises(SecretValueError):
        learn_from_answers(
            "setup",
            {"depth": "standard", "token": "ghp_" + "A1B2C3D4E5F6G7H8I9"},
            scope="global",
        )


def test_emergent_interview_promotes_learned_choices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global_file = tmp_path / "global.json"
    monkeypatch.setenv("FRACTALPUS_SKILL_PREFS_GLOBAL", str(global_file))
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    # Global preference for 'deep' depth on plan/brainstorm
    record_skill_preference("brainstorm", "depth", "deep", scope="global")
    # Repo override for 'quick' depth on plan
    record_skill_preference("plan", "depth", "quick", scope="repo", repo_root=repo_root)

    ctx = _make_context()

    # With repo_root -> repo preference 'quick' promoted
    plan_repo = generate_emergent_interview("brainstorm", ctx, repo_root=repo_root)
    depth_q_repo = next(q for q in plan_repo.rounds[0].questions if q.key == "depth")
    assert depth_q_repo.options[0].startswith("(Recommended) quick")
    assert "repo learned preference" in depth_q_repo.rationale

    # Without repo_root -> falls back to global preference 'deep'
    plan_global = generate_emergent_interview("brainstorm", ctx)
    depth_q_global = next(q for q in plan_global.rounds[0].questions if q.key == "depth")
    assert depth_q_global.options[0].startswith("(Recommended) deep")
    assert "global learned preference" in depth_q_global.rationale

    # With use_learned_prefs=False -> default dynamic recommendation ('standard')
    plan_default = generate_emergent_interview(
        "brainstorm",
        ctx,
        repo_root=repo_root,
        use_learned_prefs=False,
    )
    depth_q_default = next(q for q in plan_default.rounds[0].questions if q.key == "depth")
    assert depth_q_default.options[0].startswith("(Recommended) standard")


def test_build_parameterized_execution_spec_canonical_and_legacy_aliases() -> None:
    ctx = _make_context()
    for name in (
        "swarm-status",
        "status",
        "update",
        "upgrade",
        "setup",
        "init-org",
        "plan",
        "brainstorm",
        "mega-plan",
        "recover-intent",
        "prompts",
        "pp",
        "pcp",
        "feedback",
        "fractalpus-feedback",
        "submit-feedback",
        "megaswarm",
        "ambitionmaxx",
        "anti-monkey-paw",
        "exorcise",
        "ghost-hands",
        "podcast",
        "guide",
        "fractalpus",
    ):
        spec = build_parameterized_execution_spec(
            name,
            ctx,
            {"depth": "standard — Balanced", "gearing": "focused — Single lane"},
        )
        assert spec["skill_name"] == name
        assert spec["depth"] == "standard"
        assert spec["gearing"] == "focused"
