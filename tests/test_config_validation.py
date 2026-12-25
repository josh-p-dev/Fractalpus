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
        "l0": "synth-l0-high",
        "l1": "synth-worker-high",
        "l2": "synth-worker-medium",
        "l3": "synth-worker-medium",
        "l3_subagent": "synth-worker-low",
        "worker": "synth-worker-low",
        "subagent": "synth-worker-low",
        "peer_sniper": "synth-sniper-1",
        "role_overrides": {},
    }
    cfg["banned_models"] = {
        "universal_substrings": ["flash_lite", "claude", "opus"],
        "child_only_substrings": ["synth-l0-high"],
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": {},
    }
    cfg["gears"] = {
        "eco": {
            "models": {
                "l0": "synth-l0-high",
                "l1": "synth-worker-medium",
                "l2": "synth-worker-low",
                "worker": "synth-worker-low",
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
    cfg["models"]["l0"] = "synth-l0-high"
    res = validate_effective_config(cfg)
    assert res["ok"] is True

    # Hit in l1, l2, worker
    for tier in ("l1", "l2", "worker"):
        cfg_bad = _clean_config()
        cfg_bad["models"][tier] = "synth-l0-high"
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
    cfg_child_unban["models"]["l1"] = "synth-l0-high"
    cfg_child_unban["banned_models"]["child_only_unban_substrings"] = ["synth-l0-high"]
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
    assert isinstance(DEFAULT_OPERATIONAL_CAPS, dict) and DEFAULT_OPERATIONAL_CAPS
    for key, val in DEFAULT_OPERATIONAL_CAPS.items():
        assert isinstance(key, str) and key
        assert type(val) is int and val > 0
    assert _FALLBACK_DEFAULTS["operational_caps"] == DEFAULT_OPERATIONAL_CAPS

    # Default when cfg is None or omits operational_caps
    assert get_operational_caps(None) == DEFAULT_OPERATIONAL_CAPS
    assert get_operational_caps({}) == DEFAULT_OPERATIONAL_CAPS

    # Override merging
    merged = get_operational_caps({"operational_caps": {"max_sniper_files": 5, "stall_seconds": 600}})
    assert merged["max_sniper_files"] == 5
    assert merged["stall_seconds"] == 600
    assert merged["reservation_ttl_seconds"] == DEFAULT_OPERATIONAL_CAPS["reservation_ttl_seconds"]

    # Positive numeric bound validation
    for bad_val in (0, -1, True, "5", 1.5, None):
        with pytest.raises(ConfigError):
            get_operational_caps({"operational_caps": {"max_sniper_files": bad_val}})


def test_universal_ban_in_gear_model_list() -> None:
    for banned in ("claude-sonnet-4", "flash_lite"):
        cfg = _clean_config()
        cfg["gears"]["eco"]["models"]["worker"] = ["synth-worker-low", banned]
        res = validate_effective_config(cfg)
        assert res["ok"] is False
        assert any("gears.eco.models.worker" in c["path"] for c in res["contradictions"])


def test_child_only_ban_in_gear_model_lists_and_l0_allowed() -> None:
    def _cfg_with_high_gear() -> dict[str, Any]:
        cfg = _clean_config()
        cfg["banned_models"]["child_only_substrings"] = ["synth-l0-xhigh", "carbon"]
        cfg["gears"]["high"] = {
            "models": {
                "l0": ["synth-l0-xhigh"],
                "l1": ["synth-worker-high"],
                "l2": ["synth-worker-medium"],
                "l3": ["synth-worker-low"],
                "worker": ["synth-worker-low"],
                "native_verifier": ["synth-worker-low"],
            }
        }
        return cfg

    # Allowed in gears.high.models.l0 list
    cfg_ok = _cfg_with_high_gear()
    res_ok = validate_effective_config(cfg_ok)
    assert res_ok["ok"] is True

    # Denied in l2, l3, native_verifier lists
    for tier in ("l2", "l3", "native_verifier"):
        for banned in ("synth-l0-xhigh", "carbon"):
            cfg_bad = _cfg_with_high_gear()
            cfg_bad["gears"]["high"]["models"][tier] = ["synth-worker-low", banned]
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
    for nested in ([["synth-worker-low", "claude-sonnet-4"]], (("synth-worker-low", "flash_lite"),)):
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
