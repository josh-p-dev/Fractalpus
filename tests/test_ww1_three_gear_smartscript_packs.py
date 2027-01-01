"""Behavioral tests for WW-1 3-Gear SmartScript Packs (#7318)."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.smartscripts import model_autoroute_pack, skill_ops_packs, stack_packs

try:
    from scripts.config_loader import MODEL_SLUG_JEV_1_16_0
except ModuleNotFoundError:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

EXPECTED_DEPOT_URIS = {
    "depot://meta/do",
    "depot://meta/smartscript-composer",
    "depot://hunter/three_gear_shift_pulse",
}


def _assert_valid_three_gear_envelope(envelope: dict) -> None:
    assert envelope["cognitive_architecture"] == "three_gear_composable"
    assert envelope["s1"]["model"] == MODEL_SLUG_JEV_1_16_0
    assert envelope["s2"]["model"] == "deepseek-v4.1-flash-1214:floor"
    assert "codex_astra" in envelope["subscription_harnesses"]
    assert "gemini_cli" in envelope["subscription_harnesses"]
    assert EXPECTED_DEPOT_URIS.issubset(set(envelope["depot_uris"]))
    armor = envelope["armor_envelope"]
    assert armor["anti_flattening"] is True
    assert armor["require_honest_tier_receipt"] is True
    assert armor["allow_offline_s0_only_as_live"] is False


def test_model_autoroute_three_gear_envelope_and_receipts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_autoroute_pack.shutil, "which", lambda _name: None)
    envelope = model_autoroute_pack.build_model_autoroute_three_gear_envelope()
    _assert_valid_three_gear_envelope(envelope)

    offline = model_autoroute_pack.resolve_model_autoroute_tier_receipt(env={})
    assert offline["online"] is False
    assert offline["mode"] == "offline_fail_closed"
    assert offline["tiers_executed"] == ["s0_deterministic"]
    assert offline["fail_closed_reason"]

    secret_val = "sk-" + "dummy-test-value-not-real"
    online = model_autoroute_pack.resolve_model_autoroute_tier_receipt(
        env={"JEV_API_KEY": secret_val, "OPENROUTER_API_KEY": secret_val}
    )
    assert online["online"] is True
    assert online["mode"] == "online_three_gear"
    assert "s1_jev" in online["tiers_available"]
    assert "s2_deepseek" in online["tiers_available"]
    assert online["fail_closed_reason"] is None
    assert secret_val not in str(online)


def test_model_autoroute_manifest_attaches_envelope_and_blocks_banned() -> None:
    manifest = model_autoroute_pack.build_model_autoroute_manifest(env={})
    _assert_valid_three_gear_envelope(manifest["three_gear_envelope"])
    assert "tier_receipt" in manifest

    with pytest.raises(ValueError, match="banned model"):
        model_autoroute_pack.validate_model_autoroute_manifest(
            {
                "id": "bad-pack",
                "steps": [{"action": "noop", "model": "claude-3-opus"}],
            }
        )


def test_skill_ops_packs_specs_and_runners_expose_three_gear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(skill_ops_packs.shutil, "which", lambda _name: None)
    specs = skill_ops_packs.list_skill_ops_pack_specs()
    assert len(specs) == 4
    for spec in specs:
        assert spec["uses_jev"] is True
        assert spec["cost_tier"] == "three_gear"
        assert "$0" not in spec["description"]
        _assert_valid_three_gear_envelope(spec["three_gear_envelope"])

    def fake_runner(_argv: list[str], *, cwd: Path) -> tuple[int, str, str]:
        return 0, "ok\n", ""

    for runner in (
        skill_ops_packs.run_setup_and_heal,
        skill_ops_packs.run_update_and_verify,
        skill_ops_packs.run_exorcise_fast,
        skill_ops_packs.run_feedback_collect,
    ):
        res = runner(repo_root=tmp_path, runner=fake_runner, env={})
        assert res["ok"] is True
        _assert_valid_three_gear_envelope(res["three_gear_envelope"])
        assert res["tier_receipt"]["online"] is False
        assert res["tier_receipt"]["mode"] == "offline_fail_closed"


def test_stack_packs_execute_attaches_three_gear_envelope_and_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stack_packs.shutil, "which", lambda _name: None)
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")

    offline = stack_packs.execute_stack_pack("stack-python-verify", tmp_path, dry_run=True, env={})
    assert offline["ok"] is True
    _assert_valid_three_gear_envelope(offline["three_gear_envelope"])
    assert offline["tier_receipt"]["online"] is False
    assert offline["tier_receipt"]["mode"] == "offline_fail_closed"

    online = stack_packs.execute_stack_pack(
        "stack-python-verify",
        tmp_path,
        dry_run=True,
        env={"GEMINI_API_KEY": "AIza" + "synthetic-placeholder-key"},
    )
    assert online["ok"] is True
    assert online["tier_receipt"]["online"] is True
    assert online["tier_receipt"]["mode"] == "online_three_gear"
    assert "GEMINI_API_KEY" in online["tier_receipt"]["available_keys"]
