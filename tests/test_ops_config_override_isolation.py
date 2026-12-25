"""Clean-room isolation tests for `.ops/fractalpus.json` & `.ops/fractalpus.local.json` overrides.

Covers three pillars without relying on any host `.ops/fractalpus.json`:
  1. Clean temp repo isolation (zero bleed from host cwd overrides).
  2. Synthetic `.ops/fractalpus.json` and `.ops/fractalpus.local.json` override fidelity
     across `config_loader`, `org_bus`, `gear_shifting`, and `pcp_engine`.
  3. Subprocess CLI isolation (`config_loader.py`, `fractalpus_cli.py`) and
     `hooks/fractal_topology_guard.py` `_load_topology` isolation.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hooks import fractal_topology_guard
from scripts import config_loader, fractalpus_cli, gear_shifting, org_bus, pcp_engine


def _plugin_defaults() -> dict[str, Any]:
    return json.loads((_REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))


def _make_repo(
    base: Path,
    name: str,
    *,
    ops_cfg: dict[str, Any] | None = None,
    local_cfg: dict[str, Any] | None = None,
) -> Path:
    """Create an isolated temporary repo anchored by a `.git` directory marker."""
    repo = base / name
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    if ops_cfg is not None or local_cfg is not None:
        ops_dir = repo / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        if ops_cfg is not None:
            (ops_dir / "fractalpus.json").write_text(
                json.dumps(ops_cfg, indent=2),
                encoding="utf-8",
            )
        if local_cfg is not None:
            (ops_dir / "fractalpus.local.json").write_text(
                json.dumps(local_cfg, indent=2),
                encoding="utf-8",
            )
    return repo


def _synthetic_repo_a_override(tmp_path: Path) -> dict[str, Any]:
    return {
        "models": {
            "l0": "syn-l0-model",
            "l1": "syn-l1-model",
            "l2": "syn-l2-model",
            "l3": "syn-l3-model",
            "worker": "syn-worker-model",
            "allowed_l0_models": ["syn-l0-model", "syn-l0-alt"],
            "allowed_child_models": [
                "syn-l1-model",
                "syn-l2-model",
                "syn-l3-model",
                "syn-worker-model",
                "syn-role-model",
                "synban-allowed",
            ],
            "role_overrides": {
                "architect": "syn-role-model",
            },
        },
        "banned_models": {
            "mode": "replace",
            "universal_substrings": ["synban"],
            "child_only_substrings": ["synchildban"],
            "unban_substrings": [],
            "allow_overrides": ["synban-allowed"],
        },
        "gear_state": {
            "default": "high",
            "active_gear": "high",
            "min_gear": "cruise",
            "max_gear": "overdrive",
        },
        "gears": {
            "high": {
                "models": {
                    "l0": ["syn-l0-model"],
                    "l1": ["syn-l1-model"],
                    "l2": ["syn-l2-model"],
                    "l3": ["syn-l3-model"],
                    "worker": ["syn-worker-model"],
                    "peer_sniper": ["syn-sniper-model"],
                }
            }
        },
        "shift_budgets": {
            "yellow_steps": 111,
            "red_steps": 222,
            "pcp_rotation_compactions": 5,
        },
        "paths": {
            "worktree_root": str(tmp_path / "syn-worktrees"),
            "ops_runtime_dir": str(tmp_path / "syn-runtime"),
            "shifts_dir": str(tmp_path / "syn-shifts"),
        },
        "github": {
            "repo": "synthetic-org/synthetic-repo",
        },
        "topology": {
            "l2_enforce_mode": "off",
            "l2_direct_edit_soft_limit": 9,
            "max_parallel_l1": 7,
            "enforce_topology_hook": False,
            "allowed_coordinator_edit_globs": ["custom_meta/**"],
        },
    }


def _aggressive_host_override(tmp_path: Path) -> dict[str, Any]:
    return {
        "models": {
            "l0": "host-bleed-l0",
            "l1": "host-bleed-l1",
            "l2": "host-bleed-l2",
            "l3": "host-bleed-l3",
            "worker": "host-bleed-worker",
            "allowed_l0_models": ["host-bleed-l0"],
            "allowed_child_models": [
                "host-bleed-l1",
                "host-bleed-l2",
                "host-bleed-l3",
                "host-bleed-worker",
            ],
        },
        "banned_models": {
            "mode": "replace",
            "universal_substrings": ["hostban"],
        },
        "gear_state": {
            "default": "overdrive",
            "active_gear": "overdrive",
            "min_gear": "high",
            "max_gear": "overdrive",
        },
        "shift_budgets": {
            "yellow_steps": 999,
            "red_steps": 1999,
            "pcp_rotation_compactions": 9,
            "max_pcp_chars": 1234,
        },
        "paths": {
            "worktree_root": str(tmp_path / "host-bleed-wt"),
            "ops_runtime_dir": str(tmp_path / "host-bleed-rt"),
            "shifts_dir": str(tmp_path / "host-bleed-shifts"),
        },
        "github": {
            "repo": "host-bleed-org/host-bleed-repo",
        },
        "topology": {
            "l2_enforce_mode": "off",
            "l2_direct_edit_soft_limit": 42,
            "max_parallel_l1": 99,
            "enforce_topology_hook": False,
        },
    }


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Clear all FRACTALPUS_* / ANTIGRAVITY_PROJECT_ID env vars and pin user config away."""
    for key in list(os.environ):
        if key.startswith("FRACTALPUS_") or key in ("ANTIGRAVITY_PROJECT_ID", "PLUGIN_ROOT"):
            monkeypatch.delenv(key, raising=False)
    user_cfg = tmp_path / "missing-user-config.json"
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))
    monkeypatch.setenv("FRACTALPUS_ROOT", str(_REPO_ROOT))
    return user_cfg


def _sanitized_subprocess_env(user_cfg: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("FRACTALPUS_")
        and k not in ("ANTIGRAVITY_PROJECT_ID", "PLUGIN_ROOT")
    }
    env["FRACTALPUS_USER_CONFIG"] = str(user_cfg)
    env["FRACTALPUS_ROOT"] = str(_REPO_ROOT)
    return env


def _run_py_json(script_args: list[str], *, cwd: Path, env: dict[str, str]) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, "-B", *script_args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Command failed ({proc.returncode}): {script_args}\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# Pillar 1 — Clean Temp Repo Isolation (Zero Host .ops/fractalpus.json Bleed)
# ---------------------------------------------------------------------------


def test_clean_repo_returns_pure_plugin_defaults_even_under_host_override_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_env: Path,
) -> None:
    defaults = _plugin_defaults()
    clean_repo = _make_repo(tmp_path, "clean_repo")
    host_override_repo = _make_repo(
        tmp_path,
        "host_override_repo",
        ops_cfg=_aggressive_host_override(tmp_path),
    )

    cfg_before = config_loader.load_config(cwd=clean_repo)
    assert config_loader.find_repo_root(clean_repo) == clean_repo.resolve()
    assert config_loader.collect_config_overrides(cwd=clean_repo) == []

    monkeypatch.chdir(host_override_repo)
    cfg_after = config_loader.load_config(cwd=clean_repo)
    assert cfg_after == cfg_before
    assert config_loader.collect_config_overrides(cwd=clean_repo) == []

    assert cfg_after["models"]["l0"] == defaults["models"]["l0"]
    assert cfg_after["models"]["l1"] == defaults["models"]["l1"]
    assert cfg_after["models"]["l2"] == defaults["models"]["l2"]
    assert cfg_after["models"]["l3"] == defaults["models"]["l3"]
    assert cfg_after["models"]["worker"] == defaults["models"]["worker"]
    assert cfg_after["models"]["role_overrides"] == defaults["models"]["role_overrides"]

    assert cfg_after["banned_models"]["universal_substrings"] == (
        defaults["banned_models"]["universal_substrings"]
    )
    assert cfg_after["banned_models"]["child_only_substrings"] == (
        defaults["banned_models"]["child_only_substrings"]
    )

    assert cfg_after["gear_state"]["default"] == defaults["gear_state"]["default"]
    assert cfg_after["gear_state"]["min_gear"] == defaults["gear_state"]["min_gear"]
    assert cfg_after["gear_state"]["max_gear"] == defaults["gear_state"]["max_gear"]

    for key in ("yellow_steps", "red_steps", "pcp_rotation_compactions", "max_pcp_chars"):
        assert cfg_after["shift_budgets"][key] == defaults["shift_budgets"][key]

    for key in ("worktree_root", "ops_runtime_dir", "current_state_path", "shifts_dir"):
        assert cfg_after["paths"][key] == defaults["paths"][key]

    assert cfg_after["github"]["repo"] == defaults["github"]["repo"]
    assert cfg_after["topology"] == defaults["topology"]


def test_clean_repo_consumers_ignore_host_override_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_env: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    defaults = _plugin_defaults()
    clean_repo = _make_repo(tmp_path, "clean_repo")
    host_override_repo = _make_repo(
        tmp_path,
        "host_override_repo",
        ops_cfg=_aggressive_host_override(tmp_path),
    )

    monkeypatch.chdir(host_override_repo)

    expected_l1 = defaults["models"]["l1"]
    assert org_bus.resolve_default_model("l1", cwd=clean_repo) == expected_l1
    org_bus.validate_child_model(expected_l1, cwd=clean_repo)
    assert org_bus.route_model_for_role("l1", "builder", cwd=clean_repo) == expected_l1

    clean_cfg = config_loader.load_config(cwd=clean_repo)
    resolved_gear = gear_shifting.resolve_gear(clean_cfg)
    assert resolved_gear["gear"] == defaults["gear_state"]["default"]
    assert resolved_gear["min_gear"] == defaults["gear_state"]["min_gear"]
    assert resolved_gear["max_gear"] == defaults["gear_state"]["max_gear"]

    active_gear = config_loader.resolve_active_gear_models(cwd=clean_repo)
    assert active_gear["gear"] == defaults["gear_state"]["default"]
    assert active_gear["models"]["l0"] == (
        defaults["gears"][defaults["gear_state"]["default"]]["models"]["l0"][0]
    )

    pcp_cfg = pcp_engine.load_org_config(clean_repo)
    assert pcp_cfg["github"]["repo"] == defaults["github"]["repo"]
    assert pcp_cfg["models"]["l1"] == expected_l1
    pcp_budgets = pcp_engine._resolve_shift_budgets(ws_root=clean_repo)
    assert pcp_budgets["max_pcp_chars"] == defaults["shift_budgets"]["max_pcp_chars"]
    assert (
        pcp_budgets["pcp_rotation_compactions"]
        == defaults["shift_budgets"]["pcp_rotation_compactions"]
    )

    rc_models = fractalpus_cli.cmd_models_show(
        argparse.Namespace(repo=str(clean_repo), config=None, json=True)
    )
    assert rc_models == 0
    models_out = json.loads(capsys.readouterr().out)
    assert models_out["models"]["l0"] == active_gear["models"]["l0"]
    assert models_out["models"]["l1"] == active_gear["models"]["l1"]
    assert "host-bleed" not in json.dumps(models_out)

    rc_gear = fractalpus_cli.cmd_gear_show(
        argparse.Namespace(repo=str(clean_repo), config=None, scope="org", json=True)
    )
    assert rc_gear == 0
    gear_out = json.loads(capsys.readouterr().out)
    assert gear_out["gear"] == defaults["gear_state"]["default"]
    assert gear_out["min_gear"] == defaults["gear_state"]["min_gear"]
    assert gear_out["max_gear"] == defaults["gear_state"]["max_gear"]
    assert "host-bleed" not in json.dumps(gear_out)


# ---------------------------------------------------------------------------
# Pillar 2 — Synthetic .ops/fractalpus.json & .local.json Override Fidelity
# ---------------------------------------------------------------------------


def test_repo_override_merges_all_sections_and_consumers(
    tmp_path: Path,
    isolated_env: Path,
) -> None:
    defaults = _plugin_defaults()
    ov = _synthetic_repo_a_override(tmp_path)
    repo_a = _make_repo(tmp_path, "repo_a", ops_cfg=ov)

    cfg_a = config_loader.load_config(cwd=repo_a)

    # Synthetic overrides landed cleanly
    for tier in ("l0", "l1", "l2", "l3", "worker"):
        assert cfg_a["models"][tier] == ov["models"][tier]
    assert cfg_a["models"]["allowed_l0_models"] == ov["models"]["allowed_l0_models"]
    assert cfg_a["models"]["allowed_child_models"] == ov["models"]["allowed_child_models"]
    assert cfg_a["models"]["role_overrides"]["architect"] == "syn-role-model"
    # Non-overridden plugin defaults preserved
    assert cfg_a["models"]["subagent"] == defaults["models"]["subagent"]
    assert cfg_a["models"]["role_overrides"]["verifier"] == defaults["models"]["role_overrides"]["verifier"]
    assert cfg_a["paths"]["current_state_path"] == defaults["paths"]["current_state_path"]
    assert cfg_a["github"]["enforce_issue_binding"] == defaults["github"]["enforce_issue_binding"]
    assert cfg_a["shift_budgets"]["max_pcp_chars"] == defaults["shift_budgets"]["max_pcp_chars"]

    # Helper resolvers reflect synthetic overrides
    assert config_loader.resolve_paths(cwd=repo_a)["worktree_root"] == ov["paths"]["worktree_root"]
    assert config_loader.resolve_paths(cwd=repo_a)["ops_runtime_dir"] == ov["paths"]["ops_runtime_dir"]
    assert config_loader.resolve_paths(cwd=repo_a)["shifts_dir"] == ov["paths"]["shifts_dir"]
    assert config_loader.resolve_github_repo(cwd=repo_a) == "synthetic-org/synthetic-repo"

    budgets = config_loader.resolve_shift_budgets(cwd=repo_a)
    assert budgets["yellow_steps"] == 111.0
    assert budgets["red_steps"] == 222.0
    assert budgets["pcp_rotation_compactions"] == 5.0

    # Replace-mode banned_models semantics
    assert config_loader.resolve_banned_substrings(allow_l0=True, cwd=repo_a) == ("synban",)
    assert config_loader.resolve_banned_substrings(allow_l0=False, cwd=repo_a) == (
        "synban",
        "synchildban",
    )
    assert config_loader.is_model_banned("synban-blocked", cwd=repo_a) == (True, "synban")
    assert config_loader.is_model_banned("synban-allowed", cwd=repo_a) == (False, None)
    assert config_loader.is_model_banned("claude-would-be-banned-by-default", cwd=repo_a) == (
        False,
        None,
    )

    # org_bus consumer observes overrides + ban/allow_overrides
    assert org_bus.resolve_default_model("l1", cwd=repo_a) == "syn-l1-model"
    assert org_bus.route_model_for_role("l2", "architect", cwd=repo_a) == "syn-role-model"
    org_bus.validate_child_model("synban-allowed", cwd=repo_a)
    with pytest.raises(ValueError, match="synban"):
        org_bus.validate_child_model("synban-blocked", cwd=repo_a)

    # gear_shifting consumer observes active_gear, envelope, and custom model bucket
    gear_a = gear_shifting.resolve_gear(cfg_a)
    assert gear_a["gear"] == "high"
    assert gear_a["min_gear"] == "cruise"
    assert gear_a["max_gear"] == "overdrive"
    assert gear_a["models"]["l1"] == ["syn-l1-model"]
    assert gear_a["models"]["worker"] == ["syn-worker-model"]

    # pcp_engine consumer observes overrides
    pcp_cfg_a = pcp_engine.load_org_config(repo_a)
    assert pcp_cfg_a["github"]["repo"] == "synthetic-org/synthetic-repo"
    pcp_budgets_a = pcp_engine._resolve_shift_budgets(ws_root=repo_a)
    assert pcp_budgets_a["pcp_rotation_compactions"] == 5
    assert pcp_budgets_a["max_pcp_chars"] == defaults["shift_budgets"]["max_pcp_chars"]


def test_banned_models_merge_and_unban_substrings(
    tmp_path: Path,
    isolated_env: Path,
) -> None:
    repo = _make_repo(
        tmp_path,
        "merge_unban_repo",
        ops_cfg={
            "banned_models": {
                "mode": "merge",
                "universal_substrings": ["custom-merge-ban"],
                "unban_substrings": ["hydrogen"],
                "child_only_unban_substrings": ["neon-xhigh"],
                "allow_overrides": ["custom-merge-ban-exempt"],
            }
        },
    )

    univ_bans = config_loader.resolve_banned_substrings(allow_l0=True, cwd=repo)
    assert "custom-merge-ban" in univ_bans
    assert "claude" in univ_bans
    assert "hydrogen" not in univ_bans

    child_bans = config_loader.resolve_banned_substrings(allow_l0=False, cwd=repo)
    assert "carbon" in child_bans
    assert "neon-xhigh" not in child_bans

    assert config_loader.is_model_banned("custom-merge-ban-blocked", cwd=repo) == (
        True,
        "custom-merge-ban",
    )
    assert config_loader.is_model_banned("custom-merge-ban-exempt", cwd=repo) == (False, None)
    assert config_loader.is_model_banned("hydrogen-preview", cwd=repo) == (False, None)
    assert config_loader.is_model_banned("gemini-4-neon-xhigh", allow_l0=False, cwd=repo) == (
        False,
        None,
    )


def test_local_config_precedence_and_override_attribution(
    tmp_path: Path,
    isolated_env: Path,
) -> None:
    base_ov = _synthetic_repo_a_override(tmp_path)
    local_wt = str(tmp_path / "local-worktrees")
    local_ov = {
        "paths": {"worktree_root": local_wt},
        "models": {"l2": "local-override-l2"},
        "shift_budgets": {"yellow_steps": 77},
        "github": {"repo": "local-org/local-repo"},
    }
    repo_a = _make_repo(tmp_path, "repo_a", ops_cfg=base_ov, local_cfg=local_ov)

    cfg = config_loader.load_config(cwd=repo_a)
    # .local.json beats .ops/fractalpus.json
    assert cfg["paths"]["worktree_root"] == local_wt
    assert cfg["models"]["l2"] == "local-override-l2"
    assert cfg["shift_budgets"]["yellow_steps"] == 77
    assert cfg["github"]["repo"] == "local-org/local-repo"
    # Non-overridden .ops/fractalpus.json keys remain intact
    assert cfg["paths"]["shifts_dir"] == base_ov["paths"]["shifts_dir"]
    assert cfg["models"]["l0"] == base_ov["models"]["l0"]
    assert cfg["shift_budgets"]["red_steps"] == 222

    overrides = {
        item["key"]: item for item in config_loader.collect_config_overrides(cwd=repo_a)
    }
    assert overrides["paths.worktree_root"]["layer"] == "repo:.ops/fractalpus.local.json"
    assert overrides["models.l2"]["layer"] == "repo:.ops/fractalpus.local.json"
    assert overrides["shift_budgets.yellow_steps"]["layer"] == "repo:.ops/fractalpus.local.json"
    assert overrides["github.repo"]["layer"] == "repo:.ops/fractalpus.local.json"

    assert overrides["paths.shifts_dir"]["layer"] == "repo:.ops/fractalpus.json"
    assert overrides["models.l0"]["layer"] == "repo:.ops/fractalpus.json"
    assert overrides["shift_budgets.red_steps"]["layer"] == "repo:.ops/fractalpus.json"


def test_sibling_repo_zero_cache_bleed_roundtrip(
    tmp_path: Path,
    isolated_env: Path,
) -> None:
    defaults = _plugin_defaults()
    ov = _synthetic_repo_a_override(tmp_path)
    repo_a = _make_repo(tmp_path, "repo_a", ops_cfg=ov)
    repo_b = _make_repo(tmp_path, "repo_b")

    # repo_a -> repo_b -> repo_a roundtrip
    assert config_loader.resolve_github_repo(cwd=repo_a) == "synthetic-org/synthetic-repo"
    assert org_bus.resolve_default_model("l1", cwd=repo_a) == "syn-l1-model"
    assert pcp_engine._resolve_shift_budgets(ws_root=repo_a)["pcp_rotation_compactions"] == 5

    assert config_loader.resolve_github_repo(cwd=repo_b) == defaults["github"]["repo"]
    assert config_loader.resolve_paths(cwd=repo_b)["worktree_root"] == defaults["paths"]["worktree_root"]
    assert (
        config_loader.resolve_shift_budgets(cwd=repo_b)["yellow_steps"]
        == float(defaults["shift_budgets"]["yellow_steps"])
    )
    assert org_bus.resolve_default_model("l1", cwd=repo_b) == defaults["models"]["l1"]
    assert (
        pcp_engine._resolve_shift_budgets(ws_root=repo_b)["pcp_rotation_compactions"]
        == defaults["shift_budgets"]["pcp_rotation_compactions"]
    )
    assert config_loader.collect_config_overrides(cwd=repo_b) == []

    assert config_loader.resolve_github_repo(cwd=repo_a) == "synthetic-org/synthetic-repo"
    assert org_bus.resolve_default_model("l1", cwd=repo_a) == "syn-l1-model"
    assert pcp_engine._resolve_shift_budgets(ws_root=repo_a)["pcp_rotation_compactions"] == 5


# ---------------------------------------------------------------------------
# Pillar 3 — Subprocess CLI & Hook Isolation Under Synthetic Overrides
# ---------------------------------------------------------------------------


def test_subprocess_cli_isolation_under_synthetic_repo_cwd(
    tmp_path: Path,
    isolated_env: Path,
) -> None:
    defaults = _plugin_defaults()
    ov = _synthetic_repo_a_override(tmp_path)
    repo_a = _make_repo(tmp_path, "repo_a", ops_cfg=ov)
    repo_b = _make_repo(tmp_path, "repo_b")
    env = _sanitized_subprocess_env(isolated_env)

    config_loader_script = str(_REPO_ROOT / "scripts" / "config_loader.py")
    cli_script = str(_REPO_ROOT / "scripts" / "fractalpus_cli.py")

    # 1. config_loader --summary --json for repo_a
    sum_a = _run_py_json(
        [config_loader_script, "--cwd", str(repo_a), "--summary", "--json"],
        cwd=repo_a,
        env=env,
    )
    assert sum_a["gear"] == "high"
    assert sum_a["github_repo"] == "synthetic-org/synthetic-repo"
    assert sum_a["l0_model"] == "syn-l0-model"
    assert sum_a["l1_model"] == "syn-l1-model"
    assert sum_a["l2_model"] == "syn-l2-model"
    assert sum_a["l3_model"] == "syn-l3-model"
    assert sum_a["worker_model"] == "syn-worker-model"
    assert sum_a["overrides_count"] > 0

    # 2. config_loader --summary --json for repo_b while subprocess cwd=repo_a
    sum_b = _run_py_json(
        [config_loader_script, "--cwd", str(repo_b), "--summary", "--json"],
        cwd=repo_a,
        env=env,
    )
    assert sum_b["gear"] == defaults["gear_state"]["default"]
    assert sum_b["github_repo"] == (defaults["github"]["repo"] or "none")
    assert sum_b["l0_model"] == defaults["models"]["l0"]
    assert sum_b["l1_model"] == defaults["models"]["l1"]
    assert sum_b["l2_model"] == defaults["models"]["l2"]
    assert sum_b["l3_model"] == defaults["models"]["l3"]
    assert sum_b["worker_model"] == defaults["models"]["worker"]
    assert sum_b["overrides_count"] == 0

    # 3 & 4. fractalpus_cli.py models show --repo repo_a vs repo_b (cwd=repo_a)
    models_a = _run_py_json(
        [cli_script, "models", "show", "--repo", str(repo_a), "--json"],
        cwd=repo_a,
        env=env,
    )
    assert models_a["models"]["l0"] == "syn-l0-model"
    assert models_a["models"]["l1"] == "syn-l1-model"
    assert models_a["models"]["worker"] == "syn-worker-model"

    models_b = _run_py_json(
        [cli_script, "models", "show", "--repo", str(repo_b), "--json"],
        cwd=repo_a,
        env=env,
    )
    default_gear = defaults["gear_state"]["default"]
    assert models_b["models"]["l0"] == defaults["gears"][default_gear]["models"]["l0"][0]
    assert models_b["models"]["l1"] == defaults["gears"][default_gear]["models"]["l1"][0]
    assert "syn-" not in json.dumps(models_b)

    # 5 & 6. fractalpus_cli.py gear show --repo repo_a vs repo_b (cwd=repo_a)
    gear_a = _run_py_json(
        [cli_script, "gear", "show", "--repo", str(repo_a), "--json"],
        cwd=repo_a,
        env=env,
    )
    assert gear_a["gear"] == "high"
    assert gear_a["min_gear"] == "cruise"
    assert gear_a["max_gear"] == "overdrive"
    assert gear_a["models"]["l1"] == ["syn-l1-model"]

    gear_b = _run_py_json(
        [cli_script, "gear", "show", "--repo", str(repo_b), "--json"],
        cwd=repo_a,
        env=env,
    )
    assert gear_b["gear"] == default_gear
    assert gear_b["min_gear"] == defaults["gear_state"]["min_gear"]
    assert gear_b["max_gear"] == defaults["gear_state"]["max_gear"]
    assert "syn-" not in json.dumps(gear_b)


def test_topology_guard_load_topology_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_env: Path,
) -> None:
    defaults = _plugin_defaults()
    repo_a = _make_repo(tmp_path, "repo_a", ops_cfg=_synthetic_repo_a_override(tmp_path))
    repo_b = _make_repo(tmp_path, "repo_b")

    monkeypatch.chdir(repo_a)

    topo_a = fractal_topology_guard._load_topology(repo_a)
    assert topo_a["l2_enforce_mode"] == "off"
    assert topo_a["l2_direct_edit_soft_limit"] == 9
    assert topo_a["max_parallel_l1"] == 7
    assert topo_a["enforce_topology_hook"] is False
    assert topo_a["allowed_coordinator_edit_globs"] == ["custom_meta/**"]

    topo_b = fractal_topology_guard._load_topology(repo_b)
    default_topo = defaults["topology"]
    assert topo_b["l2_enforce_mode"] == default_topo["l2_enforce_mode"]
    assert topo_b["l2_direct_edit_soft_limit"] == default_topo["l2_direct_edit_soft_limit"]
    assert topo_b["max_parallel_l1"] == default_topo["max_parallel_l1"]
    assert topo_b["enforce_topology_hook"] == default_topo["enforce_topology_hook"]
    assert topo_b["allowed_coordinator_edit_globs"] == default_topo["allowed_coordinator_edit_globs"]
