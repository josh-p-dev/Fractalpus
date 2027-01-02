"""Tests for SING-37B: config_loader Strangler-Fig decomposition and mtime/size/env cache."""
from __future__ import annotations

import importlib
import json
import sys
import time
from pathlib import Path
from types import MappingProxyType

import pytest

from scripts import config_loader

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _make_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    plugin_root = tmp_path / "plugin"
    repo_root = tmp_path / "repo"
    user_cfg = tmp_path / "user_config.json"
    _write_json(
        plugin_root / "fractalpus.config.json",
        {
            "org_name": "TestOrg",
            "models": {
                "l0": "gemini-4-neon-xhigh",
                "l1": "gemini-helium-high",
                "l2": "gemini-helium-medium",
                "l3": "gemini-helium-medium",
                "worker": "gemini-helium-low",
                "subagent": "gemini-helium-low",
            },
            "shift_budgets": {
                "yellow_steps": 450,
                "red_steps": 700,
            },
        },
    )
    (repo_root / ".ops").mkdir(parents=True, exist_ok=True)
    _write_json(
        repo_root / ".ops" / "fractalpus.json",
        {"models": {"l2": "gemini-helium-medium"}, "nested": {"items": ["a", "b"]}},
    )
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.delenv("FRACTALPUS_MODEL_L2", raising=False)
    monkeypatch.delenv("FRACTALPUS_GITHUB_REPO", raising=False)
    config_loader.clear_config_cache()
    return plugin_root, repo_root, user_cfg


def test_facade_loc_budget_and_cell_imports() -> None:
    facade_path = _REPO_ROOT / "scripts" / "config_loader.py"
    loc = len(facade_path.read_text(encoding="utf-8").splitlines())
    assert loc <= 950, f"scripts/config_loader.py must be <= 950 LOC, got {loc}"

    for mod_name in (
        "fractalpus.config_cells",
        "fractalpus.config_cells.defaults_cell",
        "fractalpus.config_cells.merge_and_cache_cell",
        "fractalpus.config_cells.model_routing_cell",
        "fractalpus.config_cells.shift_budgets_cell",
        "fractalpus.config_cells.schema_validation_cell",
    ):
        mod = importlib.import_module(mod_name)
        assert mod is not None
        src = Path(mod.__file__).read_text(encoding="utf-8")
        assert "import scripts.config_loader" not in src
        assert "from scripts import config_loader" not in src


def test_mutation_isolation_and_readonly_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_root, repo_root, _ = _make_isolated_env(tmp_path, monkeypatch)

    cfg1 = config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)
    cfg1["org_name"] = "MUTATED"
    cfg1["models"]["l2"] = "MUTATED_MODEL"
    cfg1["nested"]["items"].append("MUTATED_ITEM")

    cfg2 = config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)
    assert cfg2["org_name"] == "TestOrg"
    assert cfg2["models"]["l2"] == "gemini-helium-medium"
    assert cfg2["nested"]["items"] == ["a", "b"]

    ro = config_loader.load_config_readonly(cwd=repo_root, plugin_root=plugin_root)
    assert isinstance(ro, MappingProxyType)
    assert isinstance(ro["models"], MappingProxyType)
    assert isinstance(ro["nested"]["items"], tuple)
    with pytest.raises(TypeError):
        ro["org_name"] = "NOPE"  # type: ignore[index]
    with pytest.raises(TypeError):
        ro["models"]["l2"] = "NOPE"  # type: ignore[index]


def test_cache_invalidates_on_file_change_create_delete_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_root, repo_root, _ = _make_isolated_env(tmp_path, monkeypatch)
    repo_cfg = repo_root / ".ops" / "fractalpus.json"
    local_cfg = repo_root / ".ops" / "fractalpus.local.json"

    assert config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)["models"]["l2"] == "gemini-helium-medium"

    # Modify existing file (size + content change)
    _write_json(repo_cfg, {"models": {"l2": "gemini-helium-high"}, "nested": {"items": ["x"]}})
    assert config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)["models"]["l2"] == "gemini-helium-high"

    # Create previously absent .local.json override
    _write_json(local_cfg, {"models": {"l2": "gemini-helium-low"}})
    assert config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)["models"]["l2"] == "gemini-helium-low"

    # Delete .local.json override
    local_cfg.unlink()
    assert config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)["models"]["l2"] == "gemini-helium-high"

    # Env var override invalidates immediately
    monkeypatch.setenv("FRACTALPUS_MODEL_L2", "gemini-4-neon-low")
    assert config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)["models"]["l2"] == "gemini-4-neon-low"
    monkeypatch.delenv("FRACTALPUS_MODEL_L2", raising=False)
    assert config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)["models"]["l2"] == "gemini-helium-high"


def test_facade_monkeypatch_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_root, repo_root, _ = _make_isolated_env(tmp_path, monkeypatch)

    # Warm cache first
    assert config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)["org_name"] == "TestOrg"

    # Monkeypatching _read_json_dict must bypass stale cache
    orig_read = config_loader._read_json_dict

    def _patched_read(path: Path) -> dict:
        data = orig_read(path)
        if path.name == "fractalpus.config.json":
            return {**data, "org_name": "PatchedViaReader"}
        return data

    monkeypatch.setattr(config_loader, "_read_json_dict", _patched_read)
    assert config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)["org_name"] == "PatchedViaReader"

    # Undo reader patch and test resolve_plugin_root monkeypatch
    monkeypatch.setattr(config_loader, "_read_json_dict", orig_read)
    alt_plugin = tmp_path / "alt_plugin"
    _write_json(alt_plugin / "fractalpus.config.json", {"org_name": "AltPluginOrg"})
    monkeypatch.setattr(config_loader, "resolve_plugin_root", lambda plugin_root=None: alt_plugin)
    assert config_loader.load_config(cwd=repo_root)["org_name"] == "AltPluginOrg"

    # Monkeypatching load_config must be honored by resolve_shift_budgets
    monkeypatch.setattr(
        config_loader,
        "load_config",
        lambda *args, **kwargs: {"shift_budgets": {"yellow_steps": 123, "red_steps": 456}},
    )
    sb = config_loader.resolve_shift_budgets(cwd=repo_root)
    assert sb["yellow_steps"] == 123.0
    assert sb["red_steps"] == 456.0


def test_fast_path_latency_under_1ms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_root, repo_root, _ = _make_isolated_env(tmp_path, monkeypatch)
    # Warm up cache
    config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)
    config_loader.load_config_readonly(cwd=repo_root, plugin_root=plugin_root)
    config_loader.resolve_shift_budgets(cwd=repo_root)

    n = 300
    rounds = 3
    ro_samples: list[float] = []
    lc_samples: list[float] = []
    sb_samples: list[float] = []
    for _ in range(rounds):
        t0 = time.perf_counter()
        for _ in range(n):
            config_loader.load_config_readonly(cwd=repo_root, plugin_root=plugin_root)
        t1 = time.perf_counter()
        for _ in range(n):
            config_loader.load_config(cwd=repo_root, plugin_root=plugin_root)
        t2 = time.perf_counter()
        for _ in range(n):
            config_loader.resolve_shift_budgets(cwd=repo_root)
        t3 = time.perf_counter()
        ro_samples.append((t1 - t0) * 1000.0 / n)
        lc_samples.append((t2 - t1) * 1000.0 / n)
        sb_samples.append((t3 - t2) * 1000.0 / n)

    ro_ms = sorted(ro_samples)[rounds // 2]
    lc_ms = sorted(lc_samples)[rounds // 2]
    sb_ms = sorted(sb_samples)[rounds // 2]
    assert ro_ms < 1.0, f"load_config_readonly median too slow: {ro_ms:.3f} ms/call"
    assert lc_ms < 1.0, f"load_config median too slow: {lc_ms:.3f} ms/call"
    assert sb_ms < 1.0, f"resolve_shift_budgets median too slow: {sb_ms:.3f} ms/call"


def test_cli_summary_and_parity_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc_summary = config_loader.main(["--summary", "--json"])
    assert rc_summary == 0
    out_summary = json.loads(capsys.readouterr().out.strip())
    assert "l0_model" in out_summary
    assert "l2_model" in out_summary

    rc_parity = config_loader.main(["--check-parity", "--json"])
    assert rc_parity in (0, 1)
    out_parity = json.loads(capsys.readouterr().out.strip())
    assert "ok" in out_parity
    assert "checked_keys" in out_parity


def test_clear_config_cache_helper() -> None:
    config_loader.load_config()
    config_loader.clear_config_cache()
    assert config_loader.load_config()["org_name"]
    assert "scripts.config_loader" in sys.modules
