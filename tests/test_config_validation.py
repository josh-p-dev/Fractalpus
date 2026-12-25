from __future__ import annotations

import copy
import datetime
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.config_loader import (
    DEFAULT_OPERATIONAL_CAPS,
    ConfigError,
    _FALLBACK_DEFAULTS,
    _normalize_banned_models,
    get_operational_caps,
    load_config,
    validate_constraint_provenance,
    validate_effective_config,
)


def _clean_config() -> dict[str, Any]:
    cfg = copy.deepcopy(_FALLBACK_DEFAULTS)
    # Ensure a clean baseline without any banned models
    cfg["models"] = {
        "l0": "gemini-4-neon-high",
        "l1": "gemini-helium-high",
        "l2": "gemini-helium-medium",
        "l3": "gemini-helium-medium",
        "l3_subagent": "gemini-helium-low",
        "worker": "gemini-helium-low",
        "subagent": "gemini-helium-low",
        "peer_sniper": "gpt-6.3-astra",
        "role_overrides": {},
    }
    cfg["banned_models"] = {
        "universal_substrings": ["flash_lite", "claude", "opus"],
        "child_only_substrings": ["neon-high"],
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": {},
    }
    cfg["gears"] = {
        "eco": {
            "models": {
                "l0": "gemini-4-neon-high",
                "l1": "gemini-helium-medium",
                "l2": "gemini-helium-low",
                "worker": "gemini-helium-low",
            }
        }
    }
    return cfg


def test_clean_valid_config() -> None:
    cfg = _clean_config()
    result = validate_effective_config(cfg)
    assert result["ok"] is True
    assert result["errors"] == []
    assert result["contradictions"] == []
    assert result["provenance_issues"] == []


def test_universal_ban_hits() -> None:
    # 1. Hit in l0
    cfg_l0 = _clean_config()
    cfg_l0["models"]["l0"] = "claude-3-opus"
    res_l0 = validate_effective_config(cfg_l0)
    assert res_l0["ok"] is False
    assert any(c["path"] == "models.l0" and c["model"] == "claude-3-opus" for c in res_l0["contradictions"])

    # 2. Hit in worker
    cfg_worker = _clean_config()
    cfg_worker["models"]["worker"] = "gemini-flash_lite"
    res_worker = validate_effective_config(cfg_worker)
    assert res_worker["ok"] is False
    assert any(c["path"] == "models.worker" and c["model"] == "gemini-flash_lite" for c in res_worker["contradictions"])

    # 3. Hit in role_overrides (direct model slug)
    cfg_ro_slug = _clean_config()
    cfg_ro_slug["models"]["role_overrides"] = {"architect": "claude-3-sonnet"}
    res_ro_slug = validate_effective_config(cfg_ro_slug)
    assert res_ro_slug["ok"] is False
    assert any("role_overrides" in c["path"] and c["model"] == "claude-3-sonnet" for c in res_ro_slug["contradictions"])

    # 4. Hit in role_overrides (tier alias resolving to banned tier)
    cfg_ro_tier = _clean_config()
    cfg_ro_tier["models"]["l2"] = "opus-4"
    cfg_ro_tier["models"]["role_overrides"] = {"reviewer": "l2"}
    res_ro_tier = validate_effective_config(cfg_ro_tier)
    assert res_ro_tier["ok"] is False
    assert any("models.l2" in c["path"] for c in res_ro_tier["contradictions"])
    assert any("role_overrides" in c["path"] for c in res_ro_tier["contradictions"])

    # 5. Hit in gears.eco.models.l2
    cfg_gear = _clean_config()
    cfg_gear["gears"]["eco"]["models"]["l2"] = "claude-haiku"
    res_gear = validate_effective_config(cfg_gear)
    assert res_gear["ok"] is False
    assert any(c["path"] == "gears.eco.models.l2" and c["model"] == "claude-haiku" for c in res_gear["contradictions"])


def test_child_only_ban_hits_and_l0_allowed() -> None:
    # Allowed in l0
    cfg = _clean_config()
    cfg["models"]["l0"] = "gemini-4-neon-high"
    res = validate_effective_config(cfg)
    assert res["ok"] is True

    # Hit in l1, l2, worker
    for tier in ("l1", "l2", "worker"):
        cfg_bad = _clean_config()
        cfg_bad["models"][tier] = "gemini-4-neon-high"
        res_bad = validate_effective_config(cfg_bad)
        assert res_bad["ok"] is False
        assert any(c["path"] == f"models.{tier}" for c in res_bad["contradictions"])


def test_unban_and_allow_overrides_exemptions() -> None:
    # unban_substrings exempts universal ban
    cfg_unban = _clean_config()
    cfg_unban["models"]["worker"] = "claude-3-opus"
    cfg_unban["banned_models"]["unban_substrings"] = ["claude-3-opus"]
    res_unban = validate_effective_config(cfg_unban)
    assert res_unban["ok"] is True

    # child_only_unban_substrings exempts child-only ban
    cfg_child_unban = _clean_config()
    cfg_child_unban["models"]["l1"] = "gemini-4-neon-high"
    cfg_child_unban["banned_models"]["child_only_unban_substrings"] = ["gemini-4-neon-high"]
    res_child_unban = validate_effective_config(cfg_child_unban)
    assert res_child_unban["ok"] is True

    # allow_overrides exempts specific role/tier
    cfg_allow = _clean_config()
    cfg_allow["models"]["l2"] = "claude-3-opus"
    cfg_allow["banned_models"]["allow_overrides"] = {"l2": ["claude-3-opus"]}
    res_allow = validate_effective_config(cfg_allow)
    assert res_allow["ok"] is True


def test_provenance_schema_validation() -> None:
    future_date = (datetime.date.today() + datetime.timedelta(days=30)).isoformat()
    past_date = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()

    # Valid provenance
    warnings, issues = validate_constraint_provenance(
        {
            "reason": "Cost optimization",
            "introduced_in": "v2.15",
            "expiry": future_date,
            "superseded_by": None,
        },
        path="constraints[0].provenance",
    )
    assert warnings == []
    assert issues == []

    # Missing required reason
    warnings_no_reason, issues_no_reason = validate_constraint_provenance(
        {"introduced_in": "v2.15", "expiry": future_date},
        path="constraints[0].provenance",
    )
    assert len(issues_no_reason) >= 1
    assert any("reason" in item.lower() for item in issues_no_reason)

    # Expired provenance
    warnings_exp, issues_exp = validate_constraint_provenance(
        {"reason": "Temporary", "expiry": past_date},
        path="constraints[0].provenance",
    )
    assert len(issues_exp) >= 1
    assert len(warnings_exp) >= 1
    assert any("expir" in item.lower() for item in issues_exp)

    # Superseded provenance
    warnings_sup, issues_sup = validate_constraint_provenance(
        {"reason": "Old rule", "superseded_by": "new-rule-1"},
        path="constraints[0].provenance",
    )
    assert len(issues_sup) >= 1
    assert len(warnings_sup) >= 1
    assert any("supersed" in item.lower() for item in issues_sup)

    # Config omitting provenance completely still passes cleanly
    cfg_no_prov = _clean_config()
    res_no_prov = validate_effective_config(cfg_no_prov)
    assert res_no_prov["ok"] is True
    assert res_no_prov["provenance_issues"] == []


def test_operational_caps_defaults_merging_and_bounds() -> None:
    assert DEFAULT_OPERATIONAL_CAPS == {
        "max_sniper_files": 3,
        "stall_seconds": 300,
        "reservation_ttl_seconds": 120,
        "unbranched_cmd_steps_limit": 8,
        "default_tool_spool_threshold_bytes": 16384,
    }
    assert _FALLBACK_DEFAULTS["operational_caps"] == DEFAULT_OPERATIONAL_CAPS

    # Default when cfg is None or omits operational_caps
    assert get_operational_caps(None) == DEFAULT_OPERATIONAL_CAPS
    assert get_operational_caps({}) == DEFAULT_OPERATIONAL_CAPS

    # Override merging
    merged = get_operational_caps({"operational_caps": {"max_sniper_files": 5, "stall_seconds": 600}})
    assert merged["max_sniper_files"] == 5
    assert merged["stall_seconds"] == 600
    assert merged["reservation_ttl_seconds"] == 120

    # Positive numeric bound validation
    for bad_val in (0, -1, True, "5", 1.5, None):
        with pytest.raises(ConfigError):
            get_operational_caps({"operational_caps": {"max_sniper_files": bad_val}})


def test_universal_ban_in_gear_model_list() -> None:
    for banned in ("claude-sonnet-4", "flash_lite"):
        cfg = _clean_config()
        cfg["gears"]["eco"]["models"]["worker"] = ["gemini-helium-low", banned]
        res = validate_effective_config(cfg)
        assert res["ok"] is False
        assert any("gears.eco.models.worker" in c["path"] for c in res["contradictions"])


def test_child_only_ban_in_gear_model_lists_and_l0_allowed() -> None:
    def _cfg_with_high_gear() -> dict[str, Any]:
        cfg = _clean_config()
        cfg["banned_models"]["child_only_substrings"] = ["neon-xhigh", "carbon"]
        cfg["gears"]["high"] = {
            "models": {
                "l0": ["gemini-4-neon-xhigh"],
                "l1": ["gemini-helium-high"],
                "l2": ["gemini-helium-medium"],
                "l3": ["gemini-helium-low"],
                "worker": ["gemini-helium-low"],
                "native_verifier": ["gemini-helium-low"],
            }
        }
        return cfg

    # Allowed in gears.high.models.l0 list
    cfg_ok = _cfg_with_high_gear()
    res_ok = validate_effective_config(cfg_ok)
    assert res_ok["ok"] is True

    # Denied in l2, l3, native_verifier lists
    for tier in ("l2", "l3", "native_verifier"):
        for banned in ("gemini-4-neon-xhigh", "carbon"):
            cfg_bad = _cfg_with_high_gear()
            cfg_bad["gears"]["high"]["models"][tier] = ["gemini-helium-low", banned]
            res_bad = validate_effective_config(cfg_bad)
            assert res_bad["ok"] is False
            assert any(f"gears.high.models.{tier}" in c["path"] for c in res_bad["contradictions"])


def test_unexpected_gear_tier_key_with_banned_model_list_fails() -> None:
    cfg = _clean_config()
    cfg["gears"]["eco"]["models"]["custom_tier"] = ["claude-sonnet-4"]
    res = validate_effective_config(cfg)
    assert res["ok"] is False
    assert any("gears.eco.models.custom_tier" in c["path"] for c in res["contradictions"])


def test_nested_list_and_tuple_in_gear_model_fails() -> None:
    for nested in ([["gemini-helium-low", "claude-sonnet-4"]], (("gemini-helium-low", "flash_lite"),)):
        cfg = _clean_config()
        cfg["gears"]["eco"]["models"]["worker"] = nested
        res = validate_effective_config(cfg)
        assert res["ok"] is False
        assert any("gears.eco.models.worker" in c["path"] for c in res["contradictions"])


def test_allow_overrides_list_and_dict_forms_accepted() -> None:
    # list[str] form
    norm_list = _normalize_banned_models({"allow_overrides": ["claude-3-opus", "flash_lite"]})
    assert norm_list is not None
    cfg_list = _clean_config()
    cfg_list["banned_models"]["allow_overrides"] = ["claude-3-opus", "flash_lite"]
    res_list = validate_effective_config(cfg_list)
    assert res_list["ok"] is True
    assert res_list["errors"] == []
    assert res_list["contradictions"] == []

    # dict[str, list[str]] form
    norm_dict = _normalize_banned_models({"allow_overrides": {"l2": ["claude-3-opus"]}})
    assert norm_dict is not None
    cfg_dict = _clean_config()
    cfg_dict["banned_models"]["allow_overrides"] = {"l2": ["claude-3-opus"]}
    res_dict = validate_effective_config(cfg_dict)
    assert res_dict["ok"] is True
    assert res_dict["errors"] == []
    assert res_dict["contradictions"] == []


def test_repo_fractalpus_config_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.delenv("FRACTALPUS_USER_CONFIG", raising=False)
    cfg = load_config(
        cwd=tmp_path,
        plugin_root=REPO_ROOT,
        user_config_path=tmp_path / "missing_user.json",
    )
    res = validate_effective_config(cfg)
    assert res["ok"] is True
    assert res["errors"] == []
    assert res["contradictions"] == []

    gear_names = ("eco", "cruise", "high", "overdrive")
    gears = cfg["gears"]
    model_tuples = set()
    fanout_caps = []
    for name in gear_names:
        gear = gears[name]
        models = gear["models"]
        tuple_key = tuple(
            (k, tuple(v) if isinstance(v, (list, tuple)) else v)
            for k, v in sorted(models.items())
        )
        model_tuples.add(tuple_key)
        fanout_caps.append(gear["fanout_cap"])

    assert len(model_tuples) == 4
    assert fanout_caps == [3, 5, 8, 10]

    assert cfg["cul"]["enabled"] is True
    assert cfg["jev"]["live_hooks"]["done_audit"] is True
    assert cfg["models"]["peer_sniper_enabled"] is False

    child_tiers = ("l1", "l2", "l3", "worker", "native_verifier")

    def _contains_neon_xhigh(val: Any) -> bool:
        if isinstance(val, str):
            return "gemini-4-neon-xhigh" in val
        if isinstance(val, (list, tuple)):
            return any(_contains_neon_xhigh(item) for item in val)
        return False

    for tier in child_tiers:
        if tier in cfg["models"]:
            assert not _contains_neon_xhigh(cfg["models"][tier]), f"neon-xhigh found in models.{tier}"
        for name in gear_names:
            gear_models = gears[name]["models"]
            if tier in gear_models:
                assert not _contains_neon_xhigh(gear_models[tier]), (
                    f"neon-xhigh found in gears.{name}.models.{tier}"
                )
