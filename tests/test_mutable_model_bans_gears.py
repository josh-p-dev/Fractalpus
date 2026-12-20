"""Unit tests for mutable model bans, precedence chain, gears, gear_state, and JEV config (Contracts D & E.2)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import config_loader  # noqa: E402


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _clear_fractalpus_env(monkeypatch: pytest.MonkeyPatch, home_dir: Path) -> None:
    """Isolate HOME, USERPROFILE, and all FRACTALPUS_* env vars for a test."""
    for key in list(os.environ):
        if key.startswith("FRACTALPUS_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    home = tmp_path / "home"
    plugin = tmp_path / "plugin"
    repo = tmp_path / "repo"
    home.mkdir(parents=True)
    plugin.mkdir(parents=True)
    (repo / ".ops").mkdir(parents=True)
    _clear_fractalpus_env(monkeypatch, home)
    return {
        "tmp": tmp_path,
        "home": home,
        "plugin": plugin,
        "repo": repo,
        "ops": repo / ".ops",
    }


def _canonical_full_effort_config() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "models": {
            "l0": "gemini-4-neon-high",
            "l1": "gemini-4-neon-medium",
            "l2": "gemini-helium-high",
            "l3": "gemini-helium-medium",
            "worker": "gemini-helium-medium",
            "subagent": "gemini-helium-medium",
        },
        "banned_models": {
            "mode": "merge",
            "universal_substrings": ["legacy-bad"],
            "child_only_substrings": ["child-bad"],
            "unban_substrings": [],
            "child_only_unban_substrings": [],
            "allow_overrides": ["gemini-4-neon-high"],
        },
        "gears": {
            "full-effort": {
                "rank": 50,
                "models": {
                    "l0": ["gemini-4-neon-high"],
                    "l1": ["gemini-4-neon-medium"],
                    "l2": ["gemini-helium-high"],
                    "l3": ["gemini-helium-medium"],
                    "worker": ["gemini-helium-medium"],
                },
                "ratios": {
                    "high": 1.0,
                    "medium": 0.0,
                    "low": 0.0,
                },
            }
        },
        "gear_state": {
            "active_gear": "full-effort",
            "auto_shift": False,
        },
        "jev": {
            "fail_open": True,
            "allow_shared_cache": False,
            "live_hooks": {
                "tool_output_filter": False,
                "done_audit": False,
                "merge_train_pr_gate": False,
                "watch_ingest": False,
                "routing_bandit": False,
            },
        },
    }


# ---------------------------------------------------------------------------
# 1. Full precedence chain (lowest -> highest)
# ---------------------------------------------------------------------------


def test_precedence_chain_lowest_to_highest(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = isolated_env["plugin"]
    home = isolated_env["home"]
    ops = isolated_env["ops"]
    repo = isolated_env["repo"]
    tmp = isolated_env["tmp"]

    # 1. Plugin default
    _write_json(plugin / "fractalpus.config.json", {"models": {"l2": "m-plugin"}})
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    assert cfg["models"]["l2"] == "m-plugin"

    # 2. ~/.config/fractalpus/config.json
    _write_json(
        home / ".config" / "fractalpus" / "config.json",
        {"models": {"l2": "m-xdg-user"}},
    )
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    assert cfg["models"]["l2"] == "m-xdg-user"

    # 3. ~/.fractalpus/config.json
    _write_json(
        home / ".fractalpus" / "config.json",
        {"models": {"l2": "m-dot-user"}},
    )
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    assert cfg["models"]["l2"] == "m-dot-user"

    # 4. $FRACTALPUS_USER_CONFIG
    user_cfg_path = _write_json(
        tmp / "explicit_user.json",
        {"models": {"l2": "m-env-user"}},
    )
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg_path))
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    assert cfg["models"]["l2"] == "m-env-user"

    # 5. .ops/ORG_CONFIG.json
    _write_json(ops / "ORG_CONFIG.json", {"models": {"l2": "m-org-legacy"}})
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    assert cfg["models"]["l2"] == "m-org-legacy"

    # 6. .ops/fractalpus.json
    _write_json(ops / "fractalpus.json", {"models": {"l2": "m-repo"}})
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    assert cfg["models"]["l2"] == "m-repo"

    # 7. .ops/fractalpus.local.json
    _write_json(ops / "fractalpus.local.json", {"models": {"l2": "m-repo-local"}})
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    assert cfg["models"]["l2"] == "m-repo-local"

    # 8. $FRACTALPUS_CONFIG
    explicit_cfg_path = _write_json(
        tmp / "explicit_override.json",
        {"models": {"l2": "m-explicit-cfg"}},
    )
    monkeypatch.setenv("FRACTALPUS_CONFIG", str(explicit_cfg_path))
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    assert cfg["models"]["l2"] == "m-explicit-cfg"

    # 9. Env vars (highest)
    monkeypatch.setenv("FRACTALPUS_BANNED_MODELS_MODE", "replace")
    monkeypatch.setenv("FRACTALPUS_BANNED_MODELS", "env-ban-a,env-ban-b")
    monkeypatch.setenv("FRACTALPUS_UNBAN_MODELS", "env-ban-a")
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    subs = config_loader.resolve_banned_substrings(allow_l0=True, cfg=cfg)
    assert subs == ("env-ban-b",)


# ---------------------------------------------------------------------------
# 2. banned_models.mode: "merge" vs "replace"
# ---------------------------------------------------------------------------


def test_banned_models_mode_merge_unions_lists(isolated_env: dict[str, Path]) -> None:
    plugin = isolated_env["plugin"]
    ops = isolated_env["ops"]
    repo = isolated_env["repo"]

    _write_json(
        plugin / "fractalpus.config.json",
        {
            "banned_models": {
                "universal_substrings": ["base-univ"],
                "child_only_substrings": ["base-child"],
                "allow_overrides": ["base-allowed"],
            }
        },
    )
    _write_json(
        ops / "fractalpus.json",
        {
            "banned_models": {
                "mode": "merge",
                "universal_substrings": ["repo-univ"],
                "child_only_substrings": ["repo-child"],
                "allow_overrides": ["repo-allowed"],
            }
        },
    )
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    bm = cfg["banned_models"]
    assert bm["universal_substrings"] == ["base-univ", "repo-univ"]
    assert bm["child_only_substrings"] == ["base-child", "repo-child"]
    assert bm["allow_overrides"] == ["base-allowed", "repo-allowed"]


def test_banned_models_mode_replace_resets_omitted_lists(isolated_env: dict[str, Path]) -> None:
    plugin = isolated_env["plugin"]
    ops = isolated_env["ops"]
    repo = isolated_env["repo"]

    _write_json(
        plugin / "fractalpus.config.json",
        {
            "banned_models": {
                "universal_substrings": ["base-univ"],
                "child_only_substrings": ["base-child"],
                "allow_overrides": ["base-allowed"],
            }
        },
    )
    _write_json(
        ops / "fractalpus.json",
        {
            "banned_models": {
                "mode": "replace",
                "universal_substrings": ["only-this"],
            }
        },
    )
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    bm = cfg["banned_models"]
    assert bm["universal_substrings"] == ["only-this"]
    assert bm["child_only_substrings"] == []
    assert bm["allow_overrides"] == []


# ---------------------------------------------------------------------------
# 3. Unban lists
# ---------------------------------------------------------------------------


def test_unban_substrings_removes_from_both_lists(isolated_env: dict[str, Path]) -> None:
    plugin = isolated_env["plugin"]
    ops = isolated_env["ops"]
    repo = isolated_env["repo"]

    _write_json(
        plugin / "fractalpus.config.json",
        {
            "banned_models": {
                "universal_substrings": ["alpha", "beta"],
                "child_only_substrings": ["beta", "gamma"],
            }
        },
    )
    _write_json(
        ops / "fractalpus.json",
        {
            "banned_models": {
                "unban_substrings": ["BETA"],
            }
        },
    )
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    assert cfg["banned_models"]["universal_substrings"] == ["alpha"]
    assert cfg["banned_models"]["child_only_substrings"] == ["gamma"]


def test_child_only_unban_substrings_leaves_universal_untouched(
    isolated_env: dict[str, Path],
) -> None:
    plugin = isolated_env["plugin"]
    ops = isolated_env["ops"]
    repo = isolated_env["repo"]

    _write_json(
        plugin / "fractalpus.config.json",
        {
            "banned_models": {
                "universal_substrings": ["shared-ban", "univ-only"],
                "child_only_substrings": ["shared-ban", "child-only"],
            }
        },
    )
    _write_json(
        ops / "fractalpus.json",
        {
            "banned_models": {
                "child_only_unban_substrings": ["shared-ban", "child-only"],
            }
        },
    )
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    assert cfg["banned_models"]["universal_substrings"] == ["shared-ban", "univ-only"]
    assert cfg["banned_models"]["child_only_substrings"] == []


# ---------------------------------------------------------------------------
# 4. allow_overrides
# ---------------------------------------------------------------------------


def test_allow_overrides_exact_slug_and_alias_case_insensitive(
    isolated_env: dict[str, Path],
) -> None:
    plugin = isolated_env["plugin"]
    _write_json(
        plugin / "fractalpus.config.json",
        {
            "models": {
                "aliases": {
                    "neon-fast": "gemini-4-neon-high",
                }
            },
            "banned_models": {
                "universal_substrings": ["neon"],
                "allow_overrides": ["GEMINI-4-NEON-HIGH"],
            },
        },
    )
    cfg = config_loader.load_config(cwd=isolated_env["repo"], plugin_root=plugin)

    # Exempt by exact slug (case-insensitive)
    banned, reason = config_loader.is_model_banned("gemini-4-neon-high", cfg=cfg)
    assert banned is False
    assert reason is None

    # Exempt via canonical alias
    banned_alias, reason_alias = config_loader.is_model_banned("neon-fast", cfg=cfg)
    assert banned_alias is False
    assert reason_alias is None

    # Controlled negative: banned model NOT in allow_overrides is still rejected
    banned_other, reason_other = config_loader.is_model_banned("gemini-4-neon-low", cfg=cfg)
    assert banned_other is True
    assert reason_other == "neon"


# ---------------------------------------------------------------------------
# 5. Backward compatibility
# ---------------------------------------------------------------------------


def test_legacy_list_banned_models_normalizes_to_merge_dict(
    isolated_env: dict[str, Path],
) -> None:
    plugin = isolated_env["plugin"]
    _write_json(plugin / "fractalpus.config.json", {"banned_models": ["BadA", "badb"]})
    cfg = config_loader.load_config(cwd=isolated_env["repo"], plugin_root=plugin)
    bm = cfg["banned_models"]
    assert bm["mode"] == "merge"
    assert bm["universal_substrings"] == ["bada", "badb"]
    assert bm["child_only_substrings"] == []


def test_null_banned_models_in_higher_layer_is_ignored(
    isolated_env: dict[str, Path],
) -> None:
    plugin = isolated_env["plugin"]
    ops = isolated_env["ops"]
    repo = isolated_env["repo"]

    _write_json(
        plugin / "fractalpus.config.json",
        {"banned_models": {"universal_substrings": ["keep-me"]}},
    )
    _write_json(ops / "fractalpus.json", {"banned_models": None})
    cfg = config_loader.load_config(cwd=repo, plugin_root=plugin)
    assert "keep-me" in cfg["banned_models"]["universal_substrings"]


# ---------------------------------------------------------------------------
# 6. Environment variable overrides
# ---------------------------------------------------------------------------


def test_env_banned_models_default_merges(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = isolated_env["plugin"]
    _write_json(
        plugin / "fractalpus.config.json",
        {"banned_models": {"universal_substrings": ["base-ban"]}},
    )
    monkeypatch.setenv("FRACTALPUS_BANNED_MODELS", "env-ban")
    cfg = config_loader.load_config(cwd=isolated_env["repo"], plugin_root=plugin)
    assert cfg["banned_models"]["universal_substrings"] == ["base-ban", "env-ban"]


def test_env_banned_models_replace_and_unban(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = isolated_env["plugin"]
    _write_json(
        plugin / "fractalpus.config.json",
        {
            "banned_models": {
                "universal_substrings": ["old-ban"],
                "child_only_substrings": ["old-child"],
            }
        },
    )
    monkeypatch.setenv("FRACTALPUS_BANNED_MODELS_MODE", "replace")
    monkeypatch.setenv("FRACTALPUS_BANNED_MODELS", "sub1,sub2,sub3")
    monkeypatch.setenv("FRACTALPUS_UNBAN_MODELS", "sub1,sub2")
    cfg = config_loader.load_config(cwd=isolated_env["repo"], plugin_root=plugin)
    assert cfg["banned_models"]["universal_substrings"] == ["sub3"]
    assert cfg["banned_models"]["child_only_substrings"] == []


# ---------------------------------------------------------------------------
# 7. Schema validation tests (fractalpus.config.schema.json)
# ---------------------------------------------------------------------------


def _load_schema() -> dict[str, Any]:
    schema_path = REPO_ROOT / "fractalpus.config.schema.json"
    return json.loads(schema_path.read_text(encoding="utf-8"))


def test_schema_accepts_canonical_full_effort_config() -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = _load_schema()
    jsonschema.validate(instance=_canonical_full_effort_config(), schema=schema)


def test_schema_accepts_repo_fractalpus_config() -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = _load_schema()
    repo_cfg_path = REPO_ROOT / "fractalpus.config.json"
    repo_cfg = json.loads(repo_cfg_path.read_text(encoding="utf-8"))
    jsonschema.validate(instance=repo_cfg, schema=schema)


def test_schema_accepts_all_example_presets() -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = _load_schema()
    presets = sorted((REPO_ROOT / "examples").glob("preset-*.json"))
    for preset_path in presets:
        data = json.loads(preset_path.read_text(encoding="utf-8"))
        jsonschema.validate(instance=data, schema=schema)


def test_schema_rejects_unknown_keys_in_strict_sections() -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = _load_schema()
    bad_cfg = _canonical_full_effort_config()
    bad_cfg["banned_models"]["unexpected_key"] = True
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=bad_cfg, schema=schema)


# ---------------------------------------------------------------------------
# 8. New config_loader resolvers: gears, gear_state, jev
# ---------------------------------------------------------------------------


def test_resolve_gears_and_gear_state(isolated_env: dict[str, Path]) -> None:
    plugin = isolated_env["plugin"]
    _write_json(plugin / "fractalpus.config.json", _canonical_full_effort_config())
    cfg = config_loader.load_config(cwd=isolated_env["repo"], plugin_root=plugin)

    gears = config_loader.resolve_gears(cwd=isolated_env["repo"], cfg=cfg)
    assert "full-effort" in gears
    assert gears["full-effort"]["rank"] == 50

    gear_state = config_loader.resolve_gear_state(cwd=isolated_env["repo"], cfg=cfg)
    assert gear_state["active_gear"] == "full-effort"
    assert gear_state["auto_shift"] is False


def test_resolve_jev_config_safe_defaults(isolated_env: dict[str, Path]) -> None:
    plugin = isolated_env["plugin"]
    _write_json(plugin / "fractalpus.config.json", {})
    cfg = config_loader.load_config(cwd=isolated_env["repo"], plugin_root=plugin)

    jev = config_loader.resolve_jev_config(cwd=isolated_env["repo"], cfg=cfg)
    assert jev["fail_open"] is True
    assert jev["allow_shared_cache"] is False
    live_hooks = jev.get("live_hooks") or {}
    assert isinstance(live_hooks, dict)
    for hook_name, enabled in live_hooks.items():
        assert enabled is False, f"jev.live_hooks.{hook_name} must default to False"
    # Zero secrets stored in default config
    serialized = json.dumps(jev).lower()
    for secret_term in ("api_key", "secret", "token", "password"):
        assert secret_term not in serialized


# ---------------------------------------------------------------------------
# 9. Self-test isolation regression check
# ---------------------------------------------------------------------------


def test_org_bus_self_test_isolated_from_permissive_user_config(
    tmp_path: Path,
) -> None:
    permissive = _write_json(
        tmp_path / "permissive_user.json",
        {
            "banned_models": {
                "mode": "replace",
                "universal_substrings": [],
                "child_only_substrings": [],
                "unban_substrings": ["opus", "sonnet", "haiku", "claude", "flash"],
            }
        },
    )
    env = dict(os.environ)
    env["FRACTALPUS_USER_CONFIG"] = str(permissive)
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / "org_bus.py"), "--self-test"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
