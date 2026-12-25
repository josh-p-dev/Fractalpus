"""Wave 7 v1.4.0 config schema, strict 4-tier defaults, loader hardening & doc alignment tests."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import config_loader  # noqa: E402

CONFIG_PATH = REPO_ROOT / "fractalpus.config.json"
SCHEMA_PATH = REPO_ROOT / "fractalpus.config.schema.json"

V140_SECTIONS = (
    "supervisor",
    "graveyard",
    "contract_lock",
    "merge_train",
    "adaptive_routing",
)


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. Strict 4-tier defaults (JSON, schema, fallback, resolve_topology)
# ---------------------------------------------------------------------------

def test_strict_4_tier_defaults_lockstep() -> None:
    cfg = _load_json(CONFIG_PATH)
    schema = _load_json(SCHEMA_PATH)

    expected_default_fanout = {
        "L0": "org_bus:L1",
        "L1": "org_bus:L2",
        "L2": "swarm:worker|org_bus:L3",
        "L3": "swarm:subagent",
    }
    expected_strict_fanout = {
        "L0": "org_bus:L1",
        "L1": "org_bus:L2",
        "L2": "org_bus:L3",
        "L3": "swarm:subagent",
    }

    # Default fractalpus.config.json uses strict 4-tier defaults (Wave 8D release).
    assert cfg["topology"]["fanout_law"] == expected_strict_fanout
    assert cfg["topology"]["l2_enforce_mode"] == "strict"
    assert cfg["topology"]["l2_direct_edit_soft_limit"] == 0

    topo_default = config_loader.resolve_topology(cfg=cfg)
    assert topo_default["fanout_law"] == expected_strict_fanout
    assert topo_default["l2_enforce_mode"] == "strict"
    assert topo_default["l2_direct_edit_soft_limit"] == 0

    # Fallback defaults stay in lockstep with fractalpus.config.json.
    fb = config_loader._FALLBACK_DEFAULTS["topology"]
    assert fb == cfg["topology"]
    assert fb["fanout_law"] == expected_strict_fanout
    assert fb["l2_enforce_mode"] == "strict"
    assert fb["l2_direct_edit_soft_limit"] == 0

    # resolve_topology(...) accepts strict 4-tier overrides.
    strict_override_cfg = {
        "topology": {
            "fanout_law": dict(expected_strict_fanout),
            "l2_enforce_mode": "strict",
            "l2_direct_edit_soft_limit": 0,
        }
    }
    topo_strict = config_loader.resolve_topology(cfg=strict_override_cfg)
    assert topo_strict["fanout_law"] == expected_strict_fanout
    assert topo_strict["l2_enforce_mode"] == "strict"
    assert topo_strict["l2_direct_edit_soft_limit"] == 0

    # Schema allows soft_limit: 0 for strict 4-tier L2 enforcement (Wave 8D release).
    topo_props = schema["properties"]["topology"]["properties"]
    assert topo_props["l2_direct_edit_soft_limit"]["minimum"] == 0
    assert topo_props["l2_direct_edit_soft_limit"]["default"] == 0
    assert topo_props["l2_enforce_mode"]["default"] == "strict"
    assert "strict" in topo_props["l2_enforce_mode"]["enum"]
    assert "nudge" in topo_props["l2_enforce_mode"]["enum"]

    jsonschema = pytest.importorskip("jsonschema", reason="optional jsonschema package not installed")
    validator = jsonschema.Draft202012Validator(schema)
    validator.validate(cfg)
    cfg_strict = json.loads(json.dumps(cfg))
    cfg_strict["topology"].update(strict_override_cfg["topology"])
    cfg_strict["topology"]["l2_direct_edit_soft_limit"] = 1
    validator.validate(cfg_strict)


def test_resolve_topology_allows_zero_soft_limit_and_rejects_negative_or_bool() -> None:
    topo_zero = config_loader.resolve_topology(cfg={"topology": {"l2_direct_edit_soft_limit": 0}})
    assert topo_zero["l2_direct_edit_soft_limit"] == 0

    topo_neg = config_loader.resolve_topology(cfg={"topology": {"l2_direct_edit_soft_limit": -1}})
    assert topo_neg["l2_direct_edit_soft_limit"] == 0

    topo_bool = config_loader.resolve_topology(cfg={"topology": {"l2_direct_edit_soft_limit": True}})
    assert topo_bool["l2_direct_edit_soft_limit"] == 0

    topo_pos = config_loader.resolve_topology(cfg={"topology": {"l2_direct_edit_soft_limit": 3}})
    assert topo_pos["l2_direct_edit_soft_limit"] == 3


def test_adaptive_topology_fallback_lockstep() -> None:
    cfg = _load_json(CONFIG_PATH)

    assert "adaptive_topology" in cfg
    assert "adaptive_topology" in config_loader._FALLBACK_DEFAULTS
    assert config_loader._FALLBACK_DEFAULTS["adaptive_topology"] == cfg["adaptive_topology"]
    assert config_loader._FALLBACK_DEFAULTS["adaptive_topology"]["sniper_max_files"] == 10
    assert config_loader._FALLBACK_DEFAULTS["adaptive_topology"]["direct_l1_cos_ops"] is True
    assert "sniper_max_files" not in config_loader._FALLBACK_DEFAULTS["topology"]


# ---------------------------------------------------------------------------
# 2. Optional v1.4.0 config sections, schema, and typed resolvers
# ---------------------------------------------------------------------------

def test_v140_sections_present_in_config_fallback_and_schema() -> None:
    cfg = _load_json(CONFIG_PATH)
    schema = _load_json(SCHEMA_PATH)
    props = schema["properties"]

    for section in V140_SECTIONS:
        assert section in cfg, f"Missing {section} in fractalpus.config.json"
        assert section in config_loader._FALLBACK_DEFAULTS, f"Missing {section} in _FALLBACK_DEFAULTS"
        assert cfg[section] == config_loader._FALLBACK_DEFAULTS[section]
        assert section in props, f"Missing {section} in fractalpus.config.schema.json"
        sec_schema = props[section]
        assert sec_schema["type"] == "object"
        assert sec_schema["additionalProperties"] is False
        assert set(cfg[section].keys()) == set(sec_schema["properties"].keys())


def test_v140_typed_resolvers_defaults_and_coercion() -> None:
    sup = config_loader.resolve_supervisor(cfg={})
    assert sup == {
        "enabled": True,
        "stall_seconds": 420,
        "loop_threshold": 3,
        "max_restarts": 1,
        "restart_policy": "one_for_one",
        "auto_escalate_model": True,
    }
    sup_ov = config_loader.resolve_supervisor(
        cfg={
            "supervisor": {
                "enabled": "false",
                "stall_seconds": 0,  # invalid (<1) -> fallback 420
                "loop_threshold": "5",
                "max_restarts": 0,  # valid (>=0)
                "restart_policy": "ONE_FOR_ALL",
                "auto_escalate_model": False,
            }
        }
    )
    assert sup_ov == {
        "enabled": False,
        "stall_seconds": 420,
        "loop_threshold": 5,
        "max_restarts": 0,
        "restart_policy": "one_for_all",
        "auto_escalate_model": False,
    }
    sup_bad = config_loader.resolve_supervisor(
        cfg={"supervisor": {"restart_policy": "bogus", "max_restarts": True, "loop_threshold": -2}}
    )
    assert sup_bad["restart_policy"] == "one_for_one"
    assert sup_bad["max_restarts"] == 1
    assert sup_bad["loop_threshold"] == 3

    gv = config_loader.resolve_graveyard(cfg={})
    assert gv == {
        "enabled": True,
        "path": ".ops/graveyard.jsonl",
        "inject_max_scars": 3,
        "inject_max_chars": 800,
        "require_receipt_verified": True,
    }
    gv_ov = config_loader.resolve_graveyard(
        cfg={
            "graveyard": {
                "path": "  .ops/custom_gy.jsonl  ",
                "inject_max_scars": 0,
                "inject_max_chars": -10,
                "require_receipt_verified": "no",
            }
        }
    )
    assert gv_ov["path"] == ".ops/custom_gy.jsonl"
    assert gv_ov["inject_max_scars"] == 0
    assert gv_ov["inject_max_chars"] == 800
    assert gv_ov["require_receipt_verified"] is False

    cl = config_loader.resolve_contract_lock(cfg={})
    assert cl == {"enabled": True, "lockfile": ".ops/contract.sha256"}
    cl_ov = config_loader.resolve_contract_lock(
        cfg={"contract_lock": {"enabled": False, "lockfile": "  "}}
    )
    assert cl_ov == {"enabled": False, "lockfile": ".ops/contract.sha256"}

    mt = config_loader.resolve_merge_train(cfg={})
    assert mt == {
        "enabled": True,
        "ast_interface_check": True,
        "default_test_cmd": "python -B -m pytest -q",
    }
    mt_ov = config_loader.resolve_merge_train(
        cfg={"merge_train": {"ast_interface_check": "0", "default_test_cmd": "pytest -x"}}
    )
    assert mt_ov == {
        "enabled": True,
        "ast_interface_check": False,
        "default_test_cmd": "pytest -x",
    }

    ar = config_loader.resolve_adaptive_routing(cfg={})
    assert ar == {
        "mode": "shadow",
        "ledger_path": ".ops/routing_ledger.jsonl",
        "high_risk_threshold": 0.7,
        "min_samples_for_rec": 5,
    }
    ar_ov = config_loader.resolve_adaptive_routing(
        cfg={
            "adaptive_routing": {
                "mode": "ACTIVE",
                "ledger_path": ".ops/rl.jsonl",
                "high_risk_threshold": 1.5,  # invalid (>1.0) -> fallback 0.7
                "min_samples_for_rec": 0,  # invalid (<1) -> fallback 5
            }
        }
    )
    assert ar_ov == {
        "mode": "active",
        "ledger_path": ".ops/rl.jsonl",
        "high_risk_threshold": 0.7,
        "min_samples_for_rec": 5,
    }


def test_schema_validates_config_structurally() -> None:
    cfg = _load_json(CONFIG_PATH)
    schema = _load_json(SCHEMA_PATH)

    jsonschema = pytest.importorskip("jsonschema", reason="optional jsonschema package not installed")
    validator = jsonschema.Draft202012Validator(schema)
    validator.validate(cfg)


def test_schema_banned_models_accepts_object_and_legacy_list() -> None:
    schema = _load_json(SCHEMA_PATH)
    bm_schema = schema["properties"]["banned_models"]
    assert "oneOf" in bm_schema
    types = {branch["type"] for branch in bm_schema["oneOf"]}
    assert types == {"object", "array"}


# ---------------------------------------------------------------------------
# 3. Astra P1-D1 (#16): null / empty repo banned_models never wipe plugin bans
# ---------------------------------------------------------------------------

def test_astra_p1_d1_null_or_empty_repo_banned_models_preserve_plugin_bans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no_user_config.json"))
    for env_key in (
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_BANNED_MODELS",
        "FRACTALPUS_BANNED_MODELS_MODE",
        "FRACTALPUS_UNBAN_MODELS",
    ):
        monkeypatch.delenv(env_key, raising=False)

    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    (plugin_root / "fractalpus.config.json").write_text(
        json.dumps(
            {
                "banned_models": {
                    "universal_substrings": ["claude", "anthropic"],
                    "child_only_substrings": ["neon-high"],
                }
            }
        ),
        encoding="utf-8",
    )

    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True)

    # Case 1: banned_models: null
    (ops_dir / "fractalpus.json").write_text(json.dumps({"banned_models": None}), encoding="utf-8")
    merged_null = config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)
    assert config_loader.is_model_banned("claude-3-opus", allow_l0=True, cfg=merged_null) == (True, "claude")
    assert config_loader.is_model_banned("gemini-4-neon-high", allow_l0=False, cfg=merged_null) == (
        True,
        "neon-high",
    )

    # Case 2: empty arrays in repo override
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"banned_models": {"universal_substrings": [], "child_only_substrings": []}}),
        encoding="utf-8",
    )
    merged_empty = config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)
    assert config_loader.is_model_banned("claude-3-opus", allow_l0=True, cfg=merged_empty) == (True, "claude")
    assert config_loader.is_model_banned("gemini-4-neon-high", allow_l0=False, cfg=merged_empty) == (
        True,
        "neon-high",
    )

    # Case 3: repo adds an extra ban -> unioned with plugin bans
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"banned_models": {"universal_substrings": ["forbidden-x"]}}),
        encoding="utf-8",
    )
    merged_union = config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)
    assert "claude" in merged_union["banned_models"]["universal_substrings"]
    assert "forbidden-x" in merged_union["banned_models"]["universal_substrings"]
    assert "neon-high" in merged_union["banned_models"]["child_only_substrings"]


# ---------------------------------------------------------------------------
# 4. Astra P1-D2 (#15): alias canonicalization, multi-hop, cycle guard, bans
# ---------------------------------------------------------------------------

def test_astra_p1_d2_alias_case_insensitive_multihop_and_cycle_guard() -> None:
    cfg = {
        "models": {
            "aliases": {
                "Fast": "step-2",
                "STEP-2": "gemini-helium-medium",
                "cycA": "cycB",
                "cycB": "CYCA",
            }
        }
    }
    assert config_loader.resolve_model_alias("fast", cfg) == "gemini-helium-medium"
    assert config_loader.resolve_model_alias("FAST", cfg) == "gemini-helium-medium"
    # Cycle terminates safely and preserves original input
    assert config_loader.resolve_model_alias("cycA", cfg) == "cycA"


def test_astra_p1_d2_bans_enforced_across_resolvers_and_allowlists() -> None:
    cfg = {
        "models": {
            "l0": "gemini-4-neon-high",
            "l3": "a",
            "peer_sniper": "Ban-X",
            "allowed_child_models": ["a", "gemini-helium-medium"],
            "allowed_peer_sniper_models": ["Ban-X", "gpt-6.3-astra"],
            "aliases": {
                "A": "hop",
                "HOP": "Ban-X",
            },
        },
        "banned_models": {
            "universal_substrings": ["ban"],
            "child_only_substrings": ["neon-high"],
        },
    }

    assert config_loader.is_model_banned("a", allow_l0=False, cfg=cfg) == (True, "ban")
    assert config_loader.is_model_banned("  A  ", allow_l0=True, cfg=cfg) == (True, "ban")

    with pytest.raises(ValueError, match="banned"):
        config_loader.resolve_model("l3", explicit="a", cfg=cfg)
    with pytest.raises(ValueError, match="banned"):
        config_loader.resolve_model("l3", cfg=cfg)
    with pytest.raises(ValueError, match="banned"):
        config_loader.resolve_model("l1", explicit="gemini-4-neon-high", cfg=cfg)

    allowed_child = config_loader.resolve_allowed_models(allow_l0=False, cfg=cfg)
    assert "a" not in allowed_child
    assert "Ban-X" not in allowed_child
    assert "gemini-helium-medium" in allowed_child

    allowed_peer = config_loader.resolve_allowed_peer_sniper_models(cfg=cfg)
    assert "Ban-X" not in allowed_peer
    assert "gpt-6.3-astra" in allowed_peer


# ---------------------------------------------------------------------------
# 5. Astra P1-D3 (#17): never iterate characters of string-typed ban lists
# ---------------------------------------------------------------------------

def test_astra_p1_d3_string_typed_ban_lists_rejected() -> None:
    with pytest.raises(config_loader.ConfigError, match="universal_substrings"):
        config_loader.resolve_banned_substrings(
            cfg={"banned_models": {"universal_substrings": "ban"}}
        )
    with pytest.raises(config_loader.ConfigError, match="child_only_substrings"):
        config_loader.resolve_banned_substrings(
            cfg={"banned_models": {"child_only_substrings": "ban"}}
        )
    with pytest.raises(config_loader.ConfigError):
        config_loader._deep_merge(
            {"banned_models": {"universal_substrings": ["claude"]}},
            {"banned_models": {"universal_substrings": "ban"}},
        )


# ---------------------------------------------------------------------------
# 6. Astra P1-D4 (#18): malformed JSON raises ConfigError; missing returns {}
# ---------------------------------------------------------------------------

def test_astra_p1_d4_malformed_json_raises_and_missing_returns_empty(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.json"
    assert config_loader._read_json_dict(missing) == {}

    bad = tmp_path / "bad.json"
    bad.write_text("{ invalid json !!!", encoding="utf-8")
    with pytest.raises(config_loader.ConfigError, match="Malformed JSON"):
        config_loader._read_json_dict(bad)
    # ConfigError subclasses ValueError for compatibility with existing callers
    with pytest.raises(ValueError):
        config_loader._read_json_dict(bad)

    non_obj = tmp_path / "list.json"
    non_obj.write_text('["not", "an", "object"]', encoding="utf-8")
    with pytest.raises(config_loader.ConfigError, match="JSON object"):
        config_loader._read_json_dict(non_obj)


# ---------------------------------------------------------------------------
# 7. Astra P2-1: legacy list banned_models: ["claude"] normalizes & unions
# ---------------------------------------------------------------------------

def test_astra_p2_1_legacy_list_banned_models_normalizes_and_unions() -> None:
    cfg = {"banned_models": ["claude", "  ANTHROPIC  ", "claude"]}
    assert config_loader.resolve_banned_substrings(allow_l0=True, cfg=cfg) == (
        "claude",
        "anthropic",
    )
    assert config_loader.is_model_banned("claude-3-opus", allow_l0=True, cfg=cfg) == (
        True,
        "claude",
    )

    merged = config_loader._deep_merge(
        {"banned_models": {"universal_substrings": ["carbon"], "child_only_substrings": ["neon-high"]}},
        {"banned_models": ["claude"]},
    )
    assert merged["banned_models"]["universal_substrings"] == ["carbon", "claude"]
    assert merged["banned_models"]["child_only_substrings"] == ["neon-high"]


# ---------------------------------------------------------------------------
# 8. 4-tier doc alignment checks (Astra P1-D10) — owned by sibling L3-B
# ---------------------------------------------------------------------------

def test_four_tier_doc_alignment_no_stale_only_l2_spawns() -> None:
    for rel in ("rules/AGENTS.md", "pcp/levels/l2.md", "pcp/levels/l3.md", "pcp/roles/chief_of_staff.md"):
        p = REPO_ROOT / rel
        assert p.is_file(), f"Missing {rel}"
        text = p.read_text(encoding="utf-8")
        assert "ONLY L2 spawns" not in text, f"Stale 3-tier phrasing in {rel}"
        assert "ONLY L2** spawns" not in text, f"Stale 3-tier phrasing in {rel}"
        assert "L3" in text, f"Missing L3 reference in {rel}"
