"""Behavioral and strangler-fig invariants for HYP-8B (#9619)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.smartscripts import auto_composer
from fractalpus.strangler_cells import auto_composer_helpers as helpers

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "fractalpus" / "strangler_cells" / "auto_composer_helpers.py"
COMPOSER_PATH = REPO_ROOT / "fractalpus" / "smartscripts" / "auto_composer.py"


def test_strangler_module_invariants() -> None:
    helper_text = HELPER_PATH.read_text(encoding="utf-8")
    helper_lines = helper_text.splitlines()
    composer_lines = COMPOSER_PATH.read_text(encoding="utf-8").splitlines()

    assert len(helper_lines) < 800
    assert len(composer_lines) < 2834
    assert "from datetime import UTC" not in helper_text
    assert "from fractalpus.smartscripts import auto_composer" not in helper_text
    assert "import fractalpus.smartscripts.auto_composer" not in helper_text


def test_normalize_verdict_choices_and_packing_plan() -> None:
    defaults = {"approve": "safe", "block": "unsafe"}
    assert helpers.normalize_verdict_choices(None, default_criteria=defaults) == defaults
    assert helpers.normalize_verdict_choices(["only_one"], default_criteria=defaults) == defaults
    assert helpers.normalize_verdict_choices(["yes", "no"], default_criteria=defaults) == {
        "yes": "yes",
        "no": "no",
    }
    assert helpers.packing_plan_to_dict({"num_pools": 2}) == {"num_pools": 2}


def test_check_camel_ifc_detects_unsanitized_sink_and_allows_jev_gate() -> None:
    unsanitized = {
        "nodes": [
            {"id": "src", "kind": "det", "depends_on": [], "spec": {"taint": "untrusted_external"}},
            {"id": "sink", "kind": "det", "depends_on": ["src"], "spec": {"effect_class": "write"}},
        ]
    }
    violations = auto_composer._check_camel_ifc(unsanitized)
    assert len(violations) == 1
    assert "sink" in violations[0]

    sanitized = {
        "nodes": [
            {"id": "src", "kind": "det", "depends_on": [], "spec": {"taint": "untrusted_external"}},
            {"id": "gate", "kind": "jev_s1", "depends_on": ["src"], "spec": {"sanitizes_taint": True}},
            {"id": "sink", "kind": "det", "depends_on": ["gate"], "spec": {"effect_class": "write"}},
        ]
    }
    assert auto_composer._check_camel_ifc(sanitized) == []


def test_check_deopt_policies() -> None:
    missing = {
        "nodes": [
            {"id": "act", "kind": "ghost_hands_act", "spec": {}},
        ]
    }
    assert len(auto_composer._check_deopt_policies(missing)) == 1

    valid = {
        "nodes": [
            {"id": "act", "kind": "ghost_hands_act", "spec": {"deopt_policy": {"max_retries": 1}}},
        ]
    }
    assert auto_composer._check_deopt_policies(valid) == []


def test_redirect_and_recurring_sequence_detection() -> None:
    cmds = ["pytest -q", "ruff check src", "  pytest   -q ", "ruff check src"]
    redirects = auto_composer.detect_smartscript_redirect(cmds, min_occurrences=2)
    ids = {r["smartscript_id"] for r in redirects}
    assert {"py-test", "py-lint"}.issubset(ids)

    recurring = auto_composer.detect_recurring_sequences(cmds, min_steps=2, min_occurrences=2)
    assert recurring
    assert recurring[0]["occurrences"] >= 2


def test_crystallize_three_gear_and_anti_flattening() -> None:
    manifest = auto_composer.crystallize_sequence_to_three_gear(
        ["pytest -q", "ruff check src"],
        smartscript_id="hyp8b-demo",
    )
    assert manifest["anti_flattening_verified"] is True
    auto_composer.assert_three_gear_manifest(manifest)

    broken = dict(manifest)
    broken["gears"] = {"s0": {"kind": "deterministic"}}
    with pytest.raises(ValueError, match="Anti-flattening"):
        auto_composer.assert_three_gear_manifest(broken)


def test_monkeypatch_seam_preserved_for_banned_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auto_composer, "is_model_banned_safe", lambda _m: True)
    with pytest.raises(ValueError, match="banned"):
        auto_composer.compose_multimodal_s0_s1_s2_dag("check ui", model="fake-model", offline=True)
