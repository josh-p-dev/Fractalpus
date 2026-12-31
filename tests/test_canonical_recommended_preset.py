"""Behavioral tests for the canonical $20-plan recommended model gearing preset (#5815)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

from fractalpus.skill_prefs.emergent_interview import (
    ProjectContext,
    inspect_project_context,
)
from fractalpus.skill_prefs.model_gearing_interview import (
    FOUNDER_GEARING_QUOTE,
    MODEL_TIER_KEYS,
    build_model_gearing_execution_spec,
    generate_model_gearing_interview,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

EXPECTED_CANONICAL_PRESET: dict[str, str] = {
    "l0": "gemini-4-neon-high",
    "l1": "gemini-helium-medium",
    "l2": "gemini-helium-low",
    "l3": "gemini-helium-low",
    "l3_subagent": "gemini-helium-low",
    "worker": "gemini-helium-low",
    "subagent": "gemini-helium-low",
    "peer_sniper": "gemini-helium-low",
}


def _load_config_loader() -> Any:
    path = REPO_ROOT / "scripts" / "config_loader.py"
    spec = importlib.util.spec_from_file_location("_test_config_loader_5815", str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_context(tmp_path: Path) -> ProjectContext:
    return inspect_project_context(tmp_path)


def test_default_config_matches_canonical_20_plan_preset() -> None:
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    models = cfg["models"]

    for tier, expected in EXPECTED_CANONICAL_PRESET.items():
        assert models[tier] == expected, f"Expected models.{tier}={expected!r}, got {models.get(tier)!r}"

    assert "gemini-helium-low" in models["allowed_peer_sniper_models"]
    assert models["allowed_peer_sniper_models"][0] == "gemini-helium-low"


def test_interview_surfaces_canonical_preset_as_recommended_with_founder_quote(tmp_path: Path) -> None:
    plan = generate_model_gearing_interview(_make_context(tmp_path), repo_root=tmp_path)
    assert len(plan.rounds) >= 1
    gearing_q = next(q for q in plan.rounds[0].questions if q.key == "gearing_preset")

    first_option = gearing_q.options[0]
    assert first_option.startswith("(Recommended) auto_cruise")
    assert "$20" in first_option
    assert FOUNDER_GEARING_QUOTE in first_option
    assert "gemini-4-neon-high" in first_option
    assert "gemini-helium-medium" in first_option
    assert "gemini-helium-low" in first_option


def test_config_loader_no_banned_violations_and_auto_cruise_matches_canonical(tmp_path: Path) -> None:
    cl = _load_config_loader()
    cfg = cl.load_config(cwd=tmp_path, plugin_root=REPO_ROOT)

    for tier in MODEL_TIER_KEYS:
        model_slug = cfg["models"][tier]
        is_banned, reason = cl.is_model_banned(model_slug, allow_l0=(tier in ("l0", "peer_sniper")), cfg=cfg)
        assert not is_banned, f"Canonical model {model_slug!r} for tier {tier!r} is banned: {reason}"

    spec = build_model_gearing_execution_spec(
        _make_context(tmp_path),
        {"gearing_preset": "auto_cruise"},
        repo_root=tmp_path,
    )
    assert spec["preset"] == "auto_cruise"
    for tier, expected in EXPECTED_CANONICAL_PRESET.items():
        assert spec["models"][tier] == expected, (
            f"auto_cruise drift on tier {tier!r}: expected {expected!r}, got {spec['models'].get(tier)!r}"
        )
