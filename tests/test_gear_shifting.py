"""Unit tests for automatic transmission gear shifting (Epic E / #181)."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import config_loader as cl  # noqa: E402
import fractalpus_cli  # noqa: E402
import gear_shifting as gs  # noqa: E402


def _base_cfg() -> dict:
    return {
        "banned_models": {
            "universal_substrings": ["carbon", "claude", "opus"],
            "child_only_substrings": ["neon-high"],
        },
        "gear_state": {
            "default": "cruise",
            "min_gear": "eco",
            "max_gear": "high",
            "scopes": {},
        },
        "gears": json.loads(json.dumps(gs.DEFAULT_GEARS)),
    }


def test_default_gears_schema() -> None:
    assert tuple(gs.DEFAULT_GEARS.keys()) == ("eco", "cruise", "high", "overdrive")
    for name, gdef in gs.DEFAULT_GEARS.items():
        assert set(gs.MODEL_TIERS).issubset(gdef["models"].keys()), name
        assert len(gdef["intelligence_range"]) == 2
        assert "shift_up_when" in gdef
        assert "shift_down_when" in gdef
        assert isinstance(gdef["max_escalation_pct"], int)
        assert gdef["rationale"].strip()


def test_scope_precedence_slot_gt_epic_gt_path_gt_org() -> None:
    cfg = _base_cfg()
    cfg["gear_state"]["scopes"] = {
        "path:scripts/**": {"gear": "eco", "min_gear": "eco", "max_gear": "high"},
        "epic:180": {"gear": "high", "min_gear": "eco", "max_gear": "high"},
        "slot:l2_w85e_gears": {"gear": "overdrive", "min_gear": "cruise", "max_gear": "overdrive"},
    }
    res_org = gs.resolve_gear(cfg)
    assert res_org["scope"] == "org"
    assert res_org["gear"] == "cruise"

    res_path = gs.resolve_gear(cfg, path="scripts/gear_shifting.py")
    assert res_path["scope"] == "path:scripts/**"
    assert res_path["gear"] == "eco"

    res_epic = gs.resolve_gear(cfg, epic=180, path="scripts/gear_shifting.py")
    assert res_epic["scope"] == "epic:180"
    assert res_epic["gear"] == "high"

    res_slot = gs.resolve_gear(cfg, slot="l2_w85e_gears", epic=180, path="scripts/gear_shifting.py")
    assert res_slot["scope"] == "slot:l2_w85e_gears"
    assert res_slot["gear"] == "overdrive"


def test_envelope_clamp_and_explicit_override() -> None:
    cfg = _base_cfg()
    # Autonomous shift above max_gear is clamped to high.
    clamped = gs.resolve_gear(cfg, requested_gear="overdrive", override=False)
    assert clamped["gear"] == "high"
    assert clamped["clamped"] is True
    assert clamped["reason"] == "autonomous_shift_clamped"

    # Explicit human override bypasses envelope clamp.
    overridden = gs.resolve_gear(cfg, requested_gear="overdrive", override=True)
    assert overridden["gear"] == "overdrive"
    assert overridden["clamped"] is False
    assert overridden["override"] is True
    assert overridden["reason"] == "explicit_override"


def test_banned_models_hard_clamp() -> None:
    cfg = _base_cfg()
    cfg["gears"]["high"]["models"]["l1"].append("claude-opus-4")
    cfg["gears"]["high"]["models"]["l2"].append("gemini-4-neon-high")
    cfg["gears"]["high"]["models"]["l0"].append("gemini-4-neon-high")

    res = gs.resolve_gear(cfg, requested_gear="high", override=True)
    assert "claude-opus-4" not in res["models"]["l1"]
    assert "gemini-4-neon-high" not in res["models"]["l2"]
    # child_only_substrings allows neon-high on l0
    assert "gemini-4-neon-high" in res["models"]["l0"]
    assert "claude-opus-4" in res["dropped_banned"]["l1"]
    assert "gemini-4-neon-high" in res["dropped_banned"]["l2"]


def test_ledger_audit_logging(tmp_path: Path) -> None:
    cfg = _base_cfg()
    ledger = tmp_path / ".ops" / "routing_ledger.jsonl"
    receipt = gs.apply_gear_set(
        cfg,
        gear="overdrive",
        scope="epic:180",
        override=True,
        actor_slot="human",
        reason="hard sprint",
        ledger_path=ledger,
    )
    assert receipt["to_gear"] == "overdrive"
    assert receipt["max_gear"] == "overdrive"
    lines = ledger.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["event"] == "gear_shift"
    assert entry["actor_slot"] == "human"
    assert entry["scope"] == "epic:180"
    assert entry["from_gear"] == "cruise"
    assert entry["to_gear"] == "overdrive"
    assert entry["reason"] == "hard sprint"
    assert entry["jev_status"] == "override"
    assert "timestamp" in entry


def test_cli_gear_set_and_show(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(_base_cfg()), encoding="utf-8")

    rc = fractalpus_cli.main([
        "gear", "set", "high",
        "--scope", "epic:180",
        "--min-gear", "eco",
        "--max-gear", "high",
        "--config", str(cfg_path),
        "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["scope"] == "epic:180"
    assert out["to_gear"] == "high"

    rc2 = fractalpus_cli.main([
        "gear", "show",
        "--scope", "epic:180",
        "--config", str(cfg_path),
        "--json",
    ])
    assert rc2 == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["gear"] == "high"
    assert shown["scope"] == "epic:180"
    assert shown["min_gear"] == "eco"
    assert shown["max_gear"] == "high"


def test_gear_safety_clamp_invariant_and_fallback_reason(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every gear resolves every tier to a non-empty allowed model list under strict bans."""
    cfg = _base_cfg()
    cfg["banned_models"] = {
        "universal_substrings": [
            "carbon", "neon-xhigh", "flash_lite", "flash-lite", "claude",
            "anthropic", "opus", "sonnet", "haiku", "neon-high", "neon-medium",
            "neon-low", "helium-high",
        ],
        "child_only_substrings": ["gemini-helium-medium"],
    }

    for gear_name in gs.GEAR_ORDER:
        res = gs.resolve_gear(cfg, requested_gear=gear_name, override=True)
        for tier in gs.MODEL_TIERS:
            models = res["models"][tier]
            assert models, f"{gear_name}.{tier} resolved to empty model list"
            for m in models:
                assert gs.find_banned_substring(
                    m, cfg, allow_l0=(tier in ("l0", "peer_sniper"))
                ) is None, f"{gear_name}.{tier} leaked banned model {m}"

    # Mutation-minded assertion: cruise.l1 primary bucket is strictly banned here,
    # so disabling fallback logic would leave l1 empty and omit fallback_reason.
    cruise = gs.resolve_gear(cfg, requested_gear="cruise", override=True)
    assert cruise["dropped_banned"]["l1"] == ["gemini-helium-medium"]
    assert cruise["models"]["l1"] == ["gemini-helium-low"]
    assert "l1" in cruise["fallback_reason"]
    assert "gemini-helium-low" in cruise["fallback_reason"]["l1"]

    # CLI `gear show` must expose fallback_reason and never print '(none allowed)'.
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    rc = fractalpus_cli.main(["gear", "show", "--config", str(cfg_path)])
    assert rc == 0
    stdout = capsys.readouterr().out
    assert "(none allowed)" not in stdout
    assert "fallback_reason:" in stdout
    assert "gemini-helium-low" in stdout


def _custom_full_effort_cfg() -> dict:
    cfg = _base_cfg()
    cfg["gears"]["full-effort"] = {
        "rank": 50,
        "models": {
            "l0": ["gemini-4-neon-high"],
            "l1": ["gemini-4-neon-high"],
            "l2": ["gemini-4-neon-medium"],
            "l3": ["gemini-4-neon-medium"],
            "worker": ["gemini-helium-high"],
            "peer_sniper": ["gpt-6.3-astra"],
        },
        "ratios": {
            "l0": 1.0,
            "l1": 1.0,
            "l2": 1.0,
            "l3": 1.0,
            "worker": 1.0,
            "peer_sniper": 1.0,
        },
        "intelligence_range": ["high", "high"],
        "shift_up_when": {
            "noul_min": 0.0,
            "score_min": 0.0,
            "risk_globs": ["**"],
            "repeated_errors_min": 1,
        },
        "shift_down_when": {
            "mechanical_globs": [],
            "confidence_min": 1.0,
        },
        "max_escalation_pct": 100,
        "rationale": "Canonical full-effort custom gear above overdrive.",
    }
    return cfg


def test_custom_full_effort_gear_catalog_and_resolve() -> None:
    cfg = _custom_full_effort_cfg()
    cfg["banned_models"]["allow_overrides"] = ["gemini-4-neon-high", "gemini-4-neon-medium"]

    catalog = gs.get_gears_catalog(cfg)
    assert "full-effort" in catalog
    assert catalog["full-effort"]["rank"] == 50
    assert catalog["full-effort"]["ratios"]["worker"] == 1.0
    assert catalog["full-effort"]["models"]["l0"] == ["gemini-4-neon-high"]

    resolved = gs.resolve_gear(cfg, requested_gear="full-effort", override=True)
    assert resolved["gear"] == "full-effort"
    assert resolved["override"] is True
    assert resolved["models"]["l0"] == ["gemini-4-neon-high"]
    assert resolved["models"]["l1"] == ["gemini-4-neon-high"]
    assert resolved["models"]["worker"] == ["gemini-helium-high"]


def test_get_gear_order_by_rank_and_explicit_order() -> None:
    cfg = _custom_full_effort_cfg()
    cfg["gears"]["alpha"] = {"rank": 25, "models": {"l0": ["gemini-helium-medium"]}}
    cfg["gears"]["beta"] = {"rank": 25, "models": {"l0": ["gemini-helium-medium"]}}

    order = gs.get_gear_order(cfg)
    assert tuple(order) == ("eco", "cruise", "alpha", "beta", "high", "overdrive", "full-effort")

    cfg["gear_order"] = ["eco", "alpha", "cruise", "high", "overdrive", "full-effort"]
    explicit_order = gs.get_gear_order(cfg)
    assert tuple(explicit_order) == (
        "eco",
        "alpha",
        "cruise",
        "high",
        "overdrive",
        "full-effort",
    )


def test_validate_gear_name_accepts_custom_and_rejects_unknown() -> None:
    cfg = _custom_full_effort_cfg()

    assert gs.validate_gear_name("full-effort", cfg=cfg) == "full-effort"
    assert gs.validate_gear_name("  FULL-EFFORT ", cfg=cfg) == "full-effort"

    with pytest.raises(ValueError):
        gs.validate_gear_name("warp-99", cfg=cfg)


def test_clamp_gear_across_custom_ranks() -> None:
    cfg = _custom_full_effort_cfg()
    cfg["gears"]["mid-custom"] = {"rank": 15, "models": {"l0": ["gemini-helium-medium"]}}

    assert gs.clamp_gear("full-effort", min_gear="eco", max_gear="overdrive", cfg=cfg) == "overdrive"
    assert gs.clamp_gear("full-effort", min_gear="eco", max_gear="full-effort", cfg=cfg) == "full-effort"
    assert gs.clamp_gear("eco", min_gear="mid-custom", max_gear="full-effort", cfg=cfg) == "mid-custom"
    assert gs.clamp_gear("mid-custom", min_gear="eco", max_gear="full-effort", cfg=cfg) == "mid-custom"

    with pytest.raises(ValueError):
        gs.clamp_gear("cruise", min_gear="full-effort", max_gear="high", cfg=cfg)


def test_find_banned_substring_honors_allow_overrides() -> None:
    cfg = _base_cfg()
    cfg["banned_models"]["allow_overrides"] = ["gemini-4-neon-high", "claude-opus-4"]

    assert gs.find_banned_substring("claude-opus-4", cfg=cfg, allow_l0=False) is None
    assert gs.find_banned_substring("CLAUDE-OPUS-4", cfg=cfg, allow_l0=False) is None
    assert gs.find_banned_substring("gemini-4-neon-high", cfg=cfg, allow_l0=False) is None
    assert gs.find_banned_substring("gemini-4-neon-high", cfg=cfg, allow_l0=True) is None

    # Controlled negative: unlisted banned models remain rejected.
    assert gs.find_banned_substring("claude-sonnet-4", cfg=cfg, allow_l0=False) == "claude"
    assert gs.find_banned_substring("claude-sonnet-4", cfg=cfg, allow_l0=True) == "claude"
    assert gs.find_banned_substring("carbon-1", cfg=cfg, allow_l0=False) == "carbon"


def test_live_config_allows_neon_xhigh_for_l0_only() -> None:
    """Live fractalpus.config.json routes L0 to gemini-helium-medium and allows neon-xhigh for L0 only."""
    cfg_path = Path(__file__).resolve().parent.parent / "fractalpus.config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    assert cfg["models"]["l0"] == "gemini-helium-medium"
    allowed_l0 = cfg["models"]["allowed_l0_models"]
    assert "gemini-4-neon-xhigh" in allowed_l0
    assert "gemini-neon-xhigh" in allowed_l0

    banned = cfg["banned_models"]
    assert "neon-xhigh" not in banned["universal_substrings"]
    assert "neon-xhigh" in banned["child_only_substrings"]

    assert gs.find_banned_substring("gemini-4-neon-xhigh", cfg, allow_l0=True) is None
    assert gs.find_banned_substring("gemini-4-neon-xhigh", cfg, allow_l0=False) == "neon-xhigh"

    assert "gemini-4-neon-xhigh" in cl.resolve_allowed_models(allow_l0=True, cfg=cfg)
    assert "gemini-4-neon-xhigh" not in cl.resolve_allowed_models(allow_l0=False, cfg=cfg)


def test_explain_gear_default_resolution() -> None:
    cfg = _base_cfg()
    result = gs.explain_gear(cfg)

    assert result["inputs"] == {
        "slot": None,
        "epic": None,
        "path": None,
        "requested_gear": None,
        "override": False,
    }
    assert result["gear_order"] == list(gs.get_gear_order(cfg))
    assert result["envelope"] == {
        "default_gear": "cruise",
        "min_gear": "eco",
        "max_gear": "high",
        "matched_scope": "org",
        "base_gear": "cruise",
    }
    assert set(result["thresholds"].keys()) == {
        "shift_up_when",
        "shift_down_when",
        "max_escalation_pct",
        "intelligence_range",
    }
    assert result["current_gear"] == "cruise"
    assert result["gear"] == "cruise"
    assert isinstance(result["budget_multiplier"], (int, float))
    assert not isinstance(result["budget_multiplier"], bool)
    assert result["clamped"] is False
    assert result["override"] is False
    assert result["reason"] == "scope:org"
    assert isinstance(result["rationale"], str)
    assert isinstance(result["models"], dict)
    assert isinstance(result["dropped_banned"], dict)
    assert isinstance(result["fallback_reason"], dict)
    assert json.loads(json.dumps(result)) == result


def test_explain_gear_scope_precedence() -> None:
    cfg = _base_cfg()
    cfg["gear_state"]["scopes"] = {
        "path:scripts/**": {"gear": "eco", "min_gear": "eco", "max_gear": "high"},
        "epic:180": {"gear": "high", "min_gear": "eco", "max_gear": "high"},
        "slot:l2_w85e_gears": {"gear": "overdrive", "min_gear": "cruise", "max_gear": "overdrive"},
    }

    res_org = gs.explain_gear(cfg)
    assert res_org["envelope"]["matched_scope"] == "org"
    assert res_org["envelope"]["base_gear"] == "cruise"
    assert res_org["current_gear"] == "cruise"

    res_path = gs.explain_gear(cfg, path="scripts/gear_shifting.py")
    assert res_path["envelope"]["matched_scope"] == "path:scripts/**"
    assert res_path["envelope"]["base_gear"] == "eco"
    assert res_path["current_gear"] == "eco"

    res_epic = gs.explain_gear(cfg, epic=180, path="scripts/gear_shifting.py")
    assert res_epic["envelope"]["matched_scope"] == "epic:180"
    assert res_epic["envelope"]["base_gear"] == "high"
    assert res_epic["current_gear"] == "high"

    res_slot = gs.explain_gear(cfg, slot="l2_w85e_gears", epic=180, path="scripts/gear_shifting.py")
    assert res_slot["envelope"]["matched_scope"] == "slot:l2_w85e_gears"
    assert res_slot["envelope"]["base_gear"] == "overdrive"
    assert res_slot["current_gear"] == "overdrive"


def test_explain_gear_clamped_autonomous_shift() -> None:
    cfg = _base_cfg()
    res = gs.explain_gear(cfg, requested_gear="overdrive", override=False)

    assert res["current_gear"] == "high"
    assert res["gear"] == "high"
    assert res["clamped"] is True
    assert res["override"] is False
    assert res["reason"] == "autonomous_shift_clamped"


def test_explain_gear_explicit_override() -> None:
    cfg = _base_cfg()
    res = gs.explain_gear(cfg, requested_gear="overdrive", override=True)

    assert res["current_gear"] == "overdrive"
    assert res["gear"] == "overdrive"
    assert res["clamped"] is False
    assert res["override"] is True
    assert res["reason"] == "explicit_override"


def test_gear_shifting_main_explain_with_custom_ratios(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = _custom_full_effort_cfg()
    cfg["gears"]["full-effort"]["ratios"]["l0"] = 1.75
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    rc = gs.main([
        "--explain",
        "--config", str(cfg_path),
        "--requested-gear", "full-effort",
        "--override",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["current_gear"] == "full-effort"
    assert payload["gear"] == "full-effort"
    assert payload["override"] is True
    assert payload["clamped"] is False
    assert payload["reason"] == "explicit_override"
    assert payload["budget_multiplier"] == 1.75
    assert payload["inputs"]["requested_gear"] == "full-effort"
    assert payload["inputs"]["override"] is True


def test_gear_shifting_main_format_table_default_resolve(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(_base_cfg()), encoding="utf-8")

    rc = gs.main(["--config", str(cfg_path), "--format", "table"])
    assert rc == 0
    out = capsys.readouterr().out
    assert " | " in out
    assert "-+-" in out
    for key in ("matched_scope", "min_gear", "max_gear", "gear", "clamped", "override", "reason", "models"):
        assert key in out
    assert "cruise" in out


def test_gear_shifting_main_format_table_explain(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(_base_cfg()), encoding="utf-8")

    rc = gs.main(["--explain", "--config", str(cfg_path), "--format", "table"])
    assert rc == 0
    out = capsys.readouterr().out
    assert " | " in out
    assert "-+-" in out
    for key in (
        "envelope.default_gear",
        "envelope.min_gear",
        "envelope.max_gear",
        "envelope.matched_scope",
        "envelope.base_gear",
        "thresholds.shift_up_when",
        "thresholds.shift_down_when",
        "thresholds.max_escalation_pct",
        "thresholds.intelligence_range",
        "gear",
        "clamped",
        "override",
        "budget_multiplier",
        "models",
    ):
        assert key in out


def test_gear_shifting_main_format_json_backward_compat(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(_base_cfg()), encoding="utf-8")

    rc_default = gs.main(["--config", str(cfg_path)])
    assert rc_default == 0
    out_default = capsys.readouterr().out

    rc_explicit = gs.main(["--config", str(cfg_path), "--format", "json"])
    assert rc_explicit == 0
    out_explicit = capsys.readouterr().out

    assert out_explicit == out_default
    assert json.loads(out_explicit)["gear"] == "cruise"


def test_gear_shifting_main_format_table_clamped_and_override(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(_base_cfg()), encoding="utf-8")

    rc_clamped = gs.main([
        "--config", str(cfg_path),
        "--requested-gear", "overdrive",
        "--format", "table",
    ])
    assert rc_clamped == 0
    out_clamped = capsys.readouterr().out
    assert "high" in out_clamped
    assert "True" in out_clamped
    assert "autonomous_shift_clamped" in out_clamped

    rc_override = gs.main([
        "--config", str(cfg_path),
        "--requested-gear", "overdrive",
        "--override",
        "--format", "table",
    ])
    assert rc_override == 0
    out_override = capsys.readouterr().out
    assert "overdrive" in out_override
    assert "explicit_override" in out_override

