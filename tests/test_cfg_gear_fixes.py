"""Regression tests for CFG-1, CFG-2/F-10, CFG-3, live_hooks, and spool_threshold_bytes."""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import sys

import pytest

_HELPER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
_HELPER_MOD = sys.modules.get("_sibling_loader")
if _HELPER_MOD is None:
    _HELPER_SPEC = importlib.util.spec_from_file_location("_sibling_loader", _HELPER_PATH)
    assert _HELPER_SPEC is not None and _HELPER_SPEC.loader is not None
    _HELPER_MOD = importlib.util.module_from_spec(_HELPER_SPEC)
    sys.modules["_sibling_loader"] = _HELPER_MOD
    _HELPER_SPEC.loader.exec_module(_HELPER_MOD)

cl = _HELPER_MOD.load_sibling_module("config_loader")
gs = _HELPER_MOD.load_sibling_module("gear_shifting")


def _make_isolated_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repo_cfg: dict | None = None,
    plugin_cfg: dict | None = None,
) -> tuple[Path, Path, Path]:
    """Create isolated plugin_root, repo_dir, and user_config_path under tmp_path."""
    for env_key in (
        "FRACTALPUS_ROOT",
        "PLUGIN_ROOT",
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_USER_CONFIG",
        "FRACTALPUS_MODEL_L0",
        "FRACTALPUS_MODEL_L1",
        "FRACTALPUS_MODEL_L2",
        "FRACTALPUS_MODEL_L3",
        "FRACTALPUS_MODEL_L3_SUBAGENT",
        "FRACTALPUS_MODEL_WORKER",
        "FRACTALPUS_MODEL_SUBAGENT",
        "FRACTALPUS_MODEL_PEER_SNIPER",
    ):
        monkeypatch.delenv(env_key, raising=False)

    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    if plugin_cfg is not None:
        (plugin_dir / "fractalpus.config.json").write_text(
            json.dumps(plugin_cfg), encoding="utf-8"
        )

    repo_dir = tmp_path / "repo"
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    if repo_cfg is not None:
        (ops_dir / "fractalpus.json").write_text(
            json.dumps(repo_cfg), encoding="utf-8"
        )

    user_cfg = tmp_path / "nonexistent_user_config.json"
    return plugin_dir, repo_dir, user_cfg


def _load_isolated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repo_cfg: dict | None = None,
    plugin_cfg: dict | None = None,
) -> dict:
    plugin_dir, repo_dir, user_cfg = _make_isolated_env(
        tmp_path, monkeypatch, repo_cfg=repo_cfg, plugin_cfg=plugin_cfg
    )
    return cl.load_config(
        repo_dir,
        plugin_root=plugin_dir,
        user_config_path=user_cfg,
    )


# ---------------------------------------------------------------------------
# 1. CFG-1: Custom gears, float/int/bool ranks, gear_order handling
# ---------------------------------------------------------------------------


def test_cfg1_custom_tour_gear_max_gear_resolves_without_keyerror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "gears": {"tour": {}},
            "gear_state": {"max_gear": "tour"},
        },
    )
    res = gs.resolve_gear(cfg, requested_gear="cruise")
    assert res["gear"] == "cruise"
    assert res["max_gear"] == "tour"


def test_cfg1_full_effort_custom_gear_preserves_int_and_float_ranks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "gears": {
                "full-effort": {"rank": 25.5},
                "tour": {"rank": 35},
            },
            "gear_state": {"max_gear": "full-effort"},
        },
    )
    gears = cl.resolve_gears(cfg=cfg)
    assert gears["full-effort"]["rank"] == 25.5
    assert isinstance(gears["full-effort"]["rank"], float)
    assert gears["tour"]["rank"] == 35
    assert isinstance(gears["tour"]["rank"], int)

    res = gs.resolve_gear(cfg, requested_gear="cruise")
    assert res["gear"] == "cruise"
    assert res["max_gear"] == "full-effort"


def test_cfg1_bool_rank_is_rejected_and_falls_back_to_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "gears": {
                "tour": {"rank": True},
                "cruise": {"rank": False},
            },
        },
    )
    gears = cl.resolve_gears(cfg=cfg)
    assert not isinstance(gears["tour"]["rank"], bool)
    assert gears["tour"]["rank"] == gs.CUSTOM_GEAR_DEFAULT_RANK
    assert not isinstance(gears["cruise"]["rank"], bool)
    assert gears["cruise"]["rank"] == gs.DEFAULT_GEAR_RANKS["cruise"]


def test_cfg1_legacy_default_gear_order_still_includes_custom_gear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "gears": {"tour": {}},
            "gear_order": ["eco", "cruise", "high", "overdrive"],
        },
    )
    order = gs.get_gear_order(cfg)
    assert "tour" in order
    for builtin in ("eco", "cruise", "high", "overdrive"):
        assert builtin in order


def test_cfg1_explicit_custom_gear_order_omitting_gear_raises_value_error() -> None:
    cfg = {
        "gears": {
            "eco": {"rank": 10},
            "cruise": {"rank": 20},
            "high": {"rank": 30},
            "overdrive": {"rank": 40},
            "tour": {"rank": 50},
        },
        "gear_order": ["eco", "cruise", "high"],
        "gear_state": {
            "default": "cruise",
            "min_gear": "eco",
            "max_gear": "high",
            "scopes": {},
        },
    }
    with pytest.raises(ValueError):
        gs.clamp_gear("tour", min_gear="eco", max_gear="high", cfg=cfg)

    with pytest.raises(ValueError):
        gs.apply_gear_set(cfg, gear="tour", override=True)


# ---------------------------------------------------------------------------
# 2. CFG-2 + F-10: Custom gear ledger logging & atomic rollback on error
# ---------------------------------------------------------------------------


def test_cfg2_apply_gear_set_custom_tour_writes_jsonl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "gears": {"tour": {}},
            "gear_state": {"default": "cruise", "min_gear": "eco", "max_gear": "high"},
        },
    )
    ledger = tmp_path / "routing.jsonl"
    receipt = gs.apply_gear_set(
        cfg,
        gear="tour",
        max_gear="tour",
        ledger_path=ledger,
    )
    assert receipt["to_gear"] == "tour"
    assert ledger.is_file()
    lines = ledger.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["to_gear"] == "tour"


def test_f10_validation_value_error_leaves_cfg_unmutated_and_no_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "gears": {"tour": {}},
            "gear_state": {"default": "cruise", "min_gear": "eco", "max_gear": "high"},
        },
    )
    ledger = tmp_path / "routing.jsonl"

    before_invalid = copy.deepcopy(cfg)
    with pytest.raises(ValueError):
        gs.apply_gear_set(cfg, gear="nonexistent-gear", ledger_path=ledger)
    assert cfg == before_invalid
    assert not ledger.exists() or ledger.read_text(encoding="utf-8").strip() == ""

    before_env = copy.deepcopy(cfg)
    with pytest.raises(ValueError):
        gs.apply_gear_set(
            cfg,
            gear="cruise",
            min_gear="high",
            max_gear="eco",
            ledger_path=ledger,
        )
    assert cfg == before_env
    assert not ledger.exists() or ledger.read_text(encoding="utf-8").strip() == ""


def test_f10_ledger_oserror_leaves_cfg_completely_unmutated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "gears": {"tour": {}},
            "gear_state": {"default": "cruise", "min_gear": "eco", "max_gear": "high"},
        },
    )
    before = copy.deepcopy(cfg)

    def _fail_ledger(*args, **kwargs):
        raise OSError("simulated disk full")

    monkeypatch.setattr(gs, "append_gear_ledger_entry", _fail_ledger)
    with pytest.raises(OSError, match="simulated disk full"):
        gs.apply_gear_set(
            cfg,
            gear="tour",
            max_gear="tour",
            ledger_path=tmp_path / "routing.jsonl",
        )
    assert cfg == before


# ---------------------------------------------------------------------------
# 3. CFG-3: active_gear / default sync and auto_shift preservation
# ---------------------------------------------------------------------------


def test_cfg3_active_gear_sync_and_auto_shift_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "gears": {"tour": {}},
            "gear_state": {"active_gear": "tour", "auto_shift": False},
        },
    )
    state = cl.resolve_gear_state(cfg=cfg)
    assert state["active_gear"] == "tour"
    assert state["default"] == "tour"
    assert state["auto_shift"] is False

    res = gs.resolve_gear(cfg)
    assert res["gear"] == "tour"


def test_cfg3_apply_gear_set_preserves_auto_shift_and_syncs_default_and_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "gears": {"tour": {}},
            "gear_state": {"active_gear": "tour", "auto_shift": False},
        },
    )
    receipt = gs.apply_gear_set(cfg, gear="cruise", max_gear="tour")
    assert receipt["to_gear"] == "cruise"
    assert cfg["gear_state"]["auto_shift"] is False
    assert cfg["gear_state"]["default"] == "cruise"
    assert cfg["gear_state"]["active_gear"] == "cruise"


# ---------------------------------------------------------------------------
# 4. jev.live_hooks & jev.spool_threshold_bytes
# ---------------------------------------------------------------------------


def test_jev_live_hooks_and_custom_hook_and_spool_threshold_survive_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    required_hooks = (
        "tool_output_filter",
        "post_tool_use_filter",
        "done_audit",
        "merge_train_pr_gate",
        "pr_risk",
        "watch",
        "watch_ingest",
    )
    overrides = {hook: True for hook in required_hooks}
    overrides["custom_hook"] = True

    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "jev": {
                "live_hooks": overrides,
                "spool_threshold_bytes": 1500,
            },
        },
    )
    jev = cl.resolve_jev_config(cfg=cfg)
    for hook in required_hooks:
        assert jev["live_hooks"][hook] is True, hook
    assert jev["live_hooks"]["custom_hook"] is True
    assert jev["spool_threshold_bytes"] == 1500


def test_jev_default_spool_threshold_bytes_is_4096(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load_isolated(tmp_path, monkeypatch, repo_cfg={})
    jev = cl.resolve_jev_config(cfg=cfg)
    assert isinstance(jev["spool_threshold_bytes"], int)
    assert not isinstance(jev["spool_threshold_bytes"], bool)
    assert jev["spool_threshold_bytes"] == 4096


@pytest.mark.parametrize("bad_value", [True, False, 0, -1, "1500"])
def test_jev_invalid_spool_threshold_bytes_raises_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_value: object
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "jev": {"spool_threshold_bytes": bad_value},
        },
    )
    with pytest.raises(cl.ConfigError):
        cl.resolve_jev_config(cfg=cfg)


# ---------------------------------------------------------------------------
# 5. Full E2E integration test
# ---------------------------------------------------------------------------


def test_e2e_full_effort_load_resolve_apply_persist_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_dir, repo_dir, user_cfg = _make_isolated_env(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "gears": {"full-effort": {"rank": 35.5}},
            "gear_state": {
                "active_gear": "cruise",
                "min_gear": "eco",
                "max_gear": "high",
                "auto_shift": False,
            },
        },
    )
    cfg = cl.load_config(
        repo_dir,
        plugin_root=plugin_dir,
        user_config_path=user_cfg,
    )
    initial = gs.resolve_gear(cfg)
    assert initial["gear"] == "cruise"

    ledger = tmp_path / "e2e_routing.jsonl"
    receipt = gs.apply_gear_set(
        cfg,
        gear="full-effort",
        max_gear="full-effort",
        reason="e2e promotion",
        ledger_path=ledger,
    )
    assert receipt["to_gear"] == "full-effort"

    # Persist updated config back to repo .ops/fractalpus.json and reload cleanly.
    repo_cfg_path = repo_dir / ".ops" / "fractalpus.json"
    repo_cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    reloaded = cl.load_config(
        repo_dir,
        plugin_root=plugin_dir,
        user_config_path=user_cfg,
    )
    resolved = gs.resolve_gear(reloaded)
    assert resolved["gear"] == "full-effort"
    assert cl.resolve_gear_state(cfg=reloaded)["auto_shift"] is False

    lines = ledger.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["from_gear"] == "cruise"
    assert entry["to_gear"] == "full-effort"
    assert entry["reason"] == "e2e promotion"


# ---------------------------------------------------------------------------
# 6. P0-1: Plugin config / ledger write guardrails
# ---------------------------------------------------------------------------


def test_p0_1_resolve_writable_config_path_rejects_uninitialized_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_plugin = tmp_path / "fake_plugin"
    fake_plugin.mkdir()
    (fake_plugin / "fractalpus.config.json").write_text("{}", encoding="utf-8")

    uninit_repo = tmp_path / "uninit_repo"
    uninit_repo.mkdir()
    monkeypatch.chdir(uninit_repo)

    with pytest.raises(cl.ConfigError) as exc_info:
        cl.resolve_writable_config_path(cwd=uninit_repo, plugin_root=fake_plugin)

    msg = str(exc_info.value)
    assert "fractalpus init" in msg or "~/.fractalpus/config.json" in msg


def test_p0_1_assert_not_plugin_config_path_blocks_external_allows_self_host(
    tmp_path: Path,
) -> None:
    fake_plugin = tmp_path / "fake_plugin"
    fake_plugin.mkdir()
    plugin_cfg = fake_plugin / "fractalpus.config.json"
    plugin_cfg.write_text("{}", encoding="utf-8")

    uninit_repo = tmp_path / "uninit_repo"
    uninit_repo.mkdir()

    with pytest.raises(cl.ConfigError):
        cl.assert_not_plugin_config_path(
            plugin_cfg, cwd=uninit_repo, plugin_root=fake_plugin
        )

    # Self-hosting inside the plugin repo itself is allowed.
    cl.assert_not_plugin_config_path(
        plugin_cfg, cwd=fake_plugin, plugin_root=fake_plugin
    )


def test_p0_1_apply_gear_set_rejects_plugin_ledger_path_without_mutating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uninit_repo = tmp_path / "uninit_repo"
    uninit_repo.mkdir()
    monkeypatch.chdir(uninit_repo)

    plugin_root = cl.resolve_plugin_root()
    plugin_ledger = plugin_root / ".ops" / "routing_ledger.jsonl"
    existed_before = plugin_ledger.exists()
    bytes_before = plugin_ledger.read_bytes() if existed_before else None

    cfg = {
        "gears": json.loads(json.dumps(gs.DEFAULT_GEARS)),
        "gear_state": {
            "default": "cruise",
            "min_gear": "eco",
            "max_gear": "high",
            "scopes": {},
        },
    }
    cfg_before = copy.deepcopy(cfg)

    with pytest.raises(ValueError):
        gs.apply_gear_set(cfg, gear="high", ledger_path=plugin_ledger)

    assert cfg == cfg_before
    assert list(uninit_repo.iterdir()) == []
    assert plugin_ledger.exists() == existed_before
    if existed_before:
        assert plugin_ledger.read_bytes() == bytes_before


# ---------------------------------------------------------------------------
# 7. P1-2: resolve_active_gear_models agrees with gear_shifting.resolve_gear
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("active_gear", "extra_gears"),
    [
        ("cruise", {}),
        ("high", {}),
        (
            "tour",
            {
                "tour": {
                    "rank": 25,
                    "models": {
                        "l0": ["gemini-helium-medium"],
                        "l1": ["gemini-helium-low"],
                        "l2": ["gemini-helium-low"],
                        "l3": ["gemini-helium-low"],
                        "worker": ["gemini-helium-low"],
                        "peer_sniper": ["gpt-6.3-astra"],
                    },
                }
            },
        ),
        (
            "full-effort",
            {
                "full-effort": {
                    "rank": 35,
                    "models": {
                        "l0": ["gemini-helium-medium"],
                        "l1": ["gemini-helium-medium"],
                        "l2": ["gemini-helium-medium"],
                        "l3": ["gemini-helium-medium"],
                        "worker": ["gemini-helium-low"],
                        "peer_sniper": ["gpt-6.3-astra"],
                    },
                }
            },
        ),
    ],
)
def test_p1_2_resolve_active_gear_models_matches_resolve_gear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    active_gear: str,
    extra_gears: dict,
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "gears": extra_gears,
            "gear_state": {
                "active_gear": active_gear,
                "min_gear": "eco",
                "max_gear": "overdrive",
            },
        },
    )
    resolved_gear = gs.resolve_gear(cfg)
    active_models = cl.resolve_active_gear_models(cfg=cfg)

    assert active_models["gear"] == resolved_gear["gear"]
    assert active_models["model_buckets"] == resolved_gear["models"]

    models = active_models["models"]
    for tier in ("l0", "l1", "l2", "l3", "worker", "peer_sniper"):
        expected = resolved_gear["models"][tier][0]
        assert models[tier] == expected, f"tier={tier} gear={active_gear}"

    assert models["l3_subagent"] == models["l3"]
    assert models["subagent"] == models["worker"]


# ---------------------------------------------------------------------------
# 8. Round-2 Astra fixes: P1 #11, #12, #13; P2 #3, #4, #6; P3 #1
# ---------------------------------------------------------------------------


def test_r2_p1_11_custom_rank_envelope_clamp_with_omitted_or_legacy_gear_order() -> None:
    for gear_order in (None, list(gs.GEAR_ORDER)):
        cfg = {
            "gears": {
                **json.loads(json.dumps(gs.DEFAULT_GEARS)),
                "tour": {"rank": 25.5},
            },
            "gear_state": {
                "default": "cruise",
                "min_gear": "eco",
                "max_gear": "tour",
                "scopes": {},
            },
        }
        if gear_order is not None:
            cfg["gear_order"] = gear_order

        resolved = gs.resolve_gear(cfg, requested_gear="overdrive")
        assert resolved["gear"] == "tour"
        assert resolved["max_gear"] == "tour"

    custom_order = ["eco", "tour", "cruise", "high", "overdrive"]
    cfg_custom = {
        "gears": {
            **json.loads(json.dumps(gs.DEFAULT_GEARS)),
            "tour": {"rank": 25.5},
        },
        "gear_order": custom_order,
        "gear_state": {
            "default": "cruise",
            "min_gear": "eco",
            "max_gear": "overdrive",
            "scopes": {},
        },
    }
    assert gs.get_gear_order(cfg_custom) == tuple(custom_order)


def test_r2_p1_12_resolve_writable_config_path_checks_destination_vs_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_plugin = tmp_path / "fake_plugin"
    fake_plugin.mkdir()
    plugin_cfg = fake_plugin / "fractalpus.config.json"
    plugin_cfg.write_text("{}", encoding="utf-8")

    external_cwd = tmp_path / "external_cwd"
    external_cwd.mkdir()
    monkeypatch.chdir(external_cwd)

    # External cwd + repo_root=plugin_root WITHOUT .ops/fractalpus.json
    with pytest.raises(cl.ConfigError):
        cl.resolve_writable_config_path(
            cwd=external_cwd, repo_root=fake_plugin, plugin_root=fake_plugin
        )

    # External cwd + repo_root=plugin_root WITH .ops/fractalpus.json
    plugin_ops = fake_plugin / ".ops"
    plugin_ops.mkdir()
    (plugin_ops / "fractalpus.json").write_text("{}", encoding="utf-8")
    with pytest.raises(cl.ConfigError):
        cl.resolve_writable_config_path(
            cwd=external_cwd, repo_root=fake_plugin, plugin_root=fake_plugin
        )

    # External cwd + repo_root=plugin_root + config_path=plugin_root/fractalpus.config.json
    with pytest.raises(cl.ConfigError):
        cl.resolve_writable_config_path(
            cwd=external_cwd,
            repo_root=fake_plugin,
            config_path=plugin_cfg,
            plugin_root=fake_plugin,
        )

    # Legitimate self-host: BOTH cwd and target inside plugin_root
    monkeypatch.chdir(fake_plugin)
    resolved = cl.resolve_writable_config_path(
        cwd=fake_plugin, repo_root=fake_plugin, plugin_root=fake_plugin
    )
    assert resolved == (plugin_ops / "fractalpus.json").resolve()


def test_r2_p1_13_ledger_guard_fail_closed_without_config_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    external_cwd = tmp_path / "external_cwd"
    external_cwd.mkdir()
    monkeypatch.chdir(external_cwd)

    plugin_root = Path(__file__).resolve().parent.parent
    gs_path = plugin_root / "scripts" / "gear_shifting.py"
    target_ledger = plugin_root / ".ops" / "routing_ledger.jsonl"
    existed_before = target_ledger.exists()
    bytes_before = target_ledger.read_bytes() if existed_before else None

    monkeypatch.setitem(sys.modules, "config_loader", None)
    cleaned_sys_path = [p for p in sys.path if Path(p or ".").resolve() != gs_path.parent.resolve()]
    monkeypatch.setattr(sys, "path", cleaned_sys_path)

    spec = importlib.util.spec_from_file_location("gear_shifting_isolated_r2", gs_path)
    assert spec is not None and spec.loader is not None
    isolated_gs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(isolated_gs)

    with pytest.raises(ValueError):
        isolated_gs.append_gear_ledger_entry(
            target_ledger,
            actor_slot="human",
            scope="global",
            from_gear="cruise",
            to_gear="high",
            reason="should be blocked",
        )

    assert target_ledger.exists() == existed_before
    if existed_before:
        assert target_ledger.read_bytes() == bytes_before


def test_r2_p2_3_persisted_gear_aliases_active_gear_and_deep_merge_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "gear_state": {"default": "cruise", "active_gear": "cruise"},
        },
    )
    cfg["gear_state"]["active_gear"] = "high"

    state = cl.resolve_gear_state(cfg=cfg)
    assert state["active_gear"] == "high"
    assert state["default"] == "high"
    assert gs.get_gear_state(cfg)["active_gear"] == "high"
    assert gs.resolve_gear(cfg)["gear"] == "high"

    merged = cl._deep_merge(
        {"gear_state": {"default": "cruise", "active_gear": "cruise"}},
        {"gear_state": {"default": "eco"}},
    )
    assert merged["gear_state"]["default"] == "eco"
    assert merged["gear_state"]["active_gear"] == "eco"


def test_r2_p2_4_live_hooks_normalization_precedence() -> None:
    merged = cl._deep_merge(
        {"jev": {"live_hooks": {"watch_ingest ": True}}},
        {"jev": {"live_hooks": {"watch_ingest": False}}},
    )
    jev = cl.resolve_jev_config(cfg=merged)
    assert jev["live_hooks"]["watch_ingest"] is False


def test_r2_p2_6_empty_peer_sniper_bucket_never_selects_l2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _load_isolated(
        tmp_path,
        monkeypatch,
        repo_cfg={
            "models": {"l2": "gemini-helium-high", "peer_sniper": None},
            "banned_models": ["astra"],
        },
    )
    active = cl.resolve_active_gear_models(cfg=cfg)
    assert active["model_buckets"]["peer_sniper"] == []
    assert active["models"]["peer_sniper"] == ""
    assert active["models"]["peer_sniper"] != "gemini-helium-high"

    with pytest.raises(ValueError):
        cl.resolve_model("peer_sniper", cfg=cfg)


def test_r2_p3_1_huge_integer_rank_does_not_overflow() -> None:
    huge = 10**309
    cfg = {
        "gears": {
            **json.loads(json.dumps(gs.DEFAULT_GEARS)),
            "omega": {"rank": huge},
        },
        "gear_state": {
            "default": "cruise",
            "min_gear": "eco",
            "max_gear": "omega",
            "scopes": {},
        },
    }
    order = gs.get_gear_order(cfg)
    assert order[-1] == "omega"
    assert gs.clamp_gear("omega", min_gear="eco", max_gear="overdrive", cfg=cfg) == "overdrive"
    assert gs.clamp_gear("omega", min_gear="eco", max_gear="omega", cfg=cfg) == "omega"
