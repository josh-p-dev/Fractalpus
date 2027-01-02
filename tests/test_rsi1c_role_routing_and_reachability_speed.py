"""Behavioral and adversarial tests for RSI-1C (#9653):

1. Gear alias normalization (balanced->cruise, turbo->overdrive) and valid native
   wire-mesh selections across L1/L2/L3 succeed with engine="native".
2. Adversarial -low model on non-eco L1 is rejected fail-closed with
   engine="python" and fallback_reason="native_model_below_tier_floor".
3. Out-of-range non-L1 native selection (e.g. L3 high selecting a higher-tier
   model outside tier_range) reports native_model_outside_tier_range rather than
   spurious native_model_below_tier_floor.
4. Adding, modifying, or deleting a .py file after a warm reachability cache run
   invalidates the cache immediately and catches unimported orphans.
5. Warm vs --no-cache parity produces the exact same unreachable_modules set on
   the live repository (and warm run is < 2,000 ms).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus import config_loader, org_bus
from fractalpus.bus_cells import role_routing_cell
from fractalpus.native_cutover.dispatcher import NativeHotPathDispatcher

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_shipped_cfg() -> dict:
    return json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))


def _init_git_repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    return repo


def _seed_mini_repo(root: Path) -> Path:
    pkg = root / "fractalpus"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg / "cli.py").write_text("import fractalpus\nfrom fractalpus.helper import VALUE\n", encoding="utf-8")
    return root


@pytest.mark.parametrize(
    ("level", "requested_gear", "expected_mesh_gear", "model_key"),
    [
        ("l1", "eco", "eco", "l1"),
        ("l1", "balanced", "cruise", "l1"),
        ("l1", "cruise", "cruise", "l1"),
        ("l1", "high", "high", "l1"),
        ("l1", "overdrive", "overdrive", "l1"),
        ("l1", "turbo", "overdrive", "l1"),
        ("l2", "eco", "eco", "l2"),
        ("l2", "balanced", "cruise", "l2"),
        ("l2", "cruise", "cruise", "l2"),
        ("l2", "high", "high", "l2"),
        ("l2", "overdrive", "overdrive", "l2"),
        ("l2", "turbo", "overdrive", "l2"),
        ("l3", "eco", "eco", "l3"),
        ("l3", "balanced", "cruise", "l3"),
        ("l3", "cruise", "cruise", "l3"),
        ("l3", "high", "high", "l3"),
        ("l3", "overdrive", "overdrive", "l3"),
        ("l3", "turbo", "overdrive", "l3"),
    ],
)
def test_valid_native_wire_mesh_across_levels_and_gears(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    requested_gear: str,
    expected_mesh_gear: str,
    model_key: str,
) -> None:
    fresh = _init_git_repo(tmp_path, f"native_{level}_{requested_gear}")
    role_routing_cell.reset_dispatch_policy_state()
    shipped_cfg = _load_shipped_cfg()
    monkeypatch.setattr(config_loader, "load_config", lambda _cwd=None: shipped_cfg)
    monkeypatch.setattr(role_routing_cell.config_loader, "load_config", lambda _cwd=None: shipped_cfg)

    tier_models = shipped_cfg["gears"][expected_mesh_gear]["models"][model_key]
    selected_model = next(
        (m for m in tier_models if not (level == "l1" and expected_mesh_gear != "eco" and m.lower().endswith("-low"))),
        tier_models[0],
    )
    seen_argv: list[list[str]] = []

    def _native_ok(self, domain: str, argv: list[str], *, fallback_fn, parse_json: bool = True):
        assert domain == "wire-mesh"
        seen_argv.append(list(argv))
        return SimpleNamespace(
            used_native=True,
            value={
                "topology": "SingleAgent",
                "selected_model": selected_model,
                "tier": level.upper(),
                "gear": expected_mesh_gear,
            },
            reason="ok",
            binary_sha256="deadbeef0123",
        )

    def _tx(**_kwargs):
        return {
            "selected_gear": requested_gear,
            "gear": requested_gear,
            "selected_model": selected_model,
            "tier_range": list(tier_models),
            "routing_engine": "python",
        }

    monkeypatch.setattr(NativeHotPathDispatcher, "dispatch", _native_ok)
    monkeypatch.setattr(role_routing_cell, "select_transmission_gear_and_model", _tx)
    monkeypatch.setattr(org_bus, "select_transmission_gear_and_model", _tx, raising=False)

    chosen = role_routing_cell.route_model_for_role(
        level,
        "builder" if level == "l3" else "architect",
        cwd=fresh,
        requested_gear=requested_gear,
        use_jev=False,
        emit_ledger=True,
    )
    assert seen_argv, "wire-mesh dispatcher should be invoked"
    gear_idx = seen_argv[0].index("--gear")
    assert seen_argv[0][gear_idx + 1] == expected_mesh_gear
    assert chosen == selected_model
    sr = role_routing_cell.get_last_dispatch_policy()["selection_receipt"]
    assert sr["engine"] == "native"
    assert sr["gear"] == expected_mesh_gear
    assert sr["fallback_reason"] is None


def test_adversarial_low_model_rejected_on_non_eco_l1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh = _init_git_repo(tmp_path, "adv_l1_low")
    role_routing_cell.reset_dispatch_policy_state()
    shipped_cfg = _load_shipped_cfg()
    monkeypatch.setattr(config_loader, "load_config", lambda _cwd=None: shipped_cfg)
    monkeypatch.setattr(role_routing_cell.config_loader, "load_config", lambda _cwd=None: shipped_cfg)

    l1_high = shipped_cfg["gears"]["cruise"]["models"]["l1"][0]
    l1_low = shipped_cfg["gears"]["eco"]["models"]["l2"][0]
    assert l1_low.lower().endswith("-low")

    def _native_demote(self, domain: str, argv: list[str], *, fallback_fn, parse_json: bool = True):
        return SimpleNamespace(
            used_native=True,
            value={"topology": "SingleAgent", "selected_model": l1_low, "tier": "L1", "gear": "cruise"},
            reason="ok",
            binary_sha256="badc0ffe",
        )

    def _tx(**_kwargs):
        return {
            "selected_gear": "balanced",
            "gear": "balanced",
            "selected_model": l1_high,
            "tier_range": [l1_low, l1_high],
            "routing_engine": "python",
        }

    monkeypatch.setattr(NativeHotPathDispatcher, "dispatch", _native_demote)
    monkeypatch.setattr(role_routing_cell, "select_transmission_gear_and_model", _tx)
    monkeypatch.setattr(org_bus, "select_transmission_gear_and_model", _tx, raising=False)

    chosen = role_routing_cell.route_model_for_role(
        "l1",
        "architect",
        cwd=fresh,
        requested_gear="balanced",
        use_jev=False,
        emit_ledger=True,
    )
    assert chosen == l1_high
    sr = role_routing_cell.get_last_dispatch_policy()["selection_receipt"]
    assert sr["engine"] == "python"
    assert sr["fallback_reason"] == "native_model_below_tier_floor"


def test_l3_out_of_range_reports_outside_tier_range_not_below_floor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh = _init_git_repo(tmp_path, "l3_out_of_range")
    role_routing_cell.reset_dispatch_policy_state()
    shipped_cfg = _load_shipped_cfg()
    monkeypatch.setattr(config_loader, "load_config", lambda _cwd=None: shipped_cfg)
    monkeypatch.setattr(role_routing_cell.config_loader, "load_config", lambda _cwd=None: shipped_cfg)

    l3_range = list(shipped_cfg["gears"]["overdrive"]["models"]["l3"])
    l3_default = shipped_cfg["gears"]["cruise"]["models"]["l3"][0]
    native_high = next(
        m for m in shipped_cfg["gears"]["high"]["models"]["l1"] if m not in l3_range
    )

    def _native_high(self, domain: str, argv: list[str], *, fallback_fn, parse_json: bool = True):
        return SimpleNamespace(
            used_native=True,
            value={"topology": "SingleAgent", "selected_model": native_high, "tier": "L3", "gear": "high"},
            reason="ok",
            binary_sha256="feedface",
        )

    def _tx(**_kwargs):
        return {
            "selected_gear": "high",
            "gear": "high",
            "selected_model": l3_default,
            "tier_range": l3_range,
            "routing_engine": "python",
        }

    monkeypatch.setattr(NativeHotPathDispatcher, "dispatch", _native_high)
    monkeypatch.setattr(role_routing_cell, "select_transmission_gear_and_model", _tx)
    monkeypatch.setattr(org_bus, "select_transmission_gear_and_model", _tx, raising=False)

    chosen = role_routing_cell.route_model_for_role(
        "l3",
        "builder",
        cwd=fresh,
        requested_gear="high",
        use_jev=False,
        emit_ledger=True,
    )
    assert chosen == l3_default
    sr = role_routing_cell.get_last_dispatch_policy()["selection_receipt"]
    assert sr["engine"] == "python"
    assert sr["fallback_reason"] == "native_model_outside_tier_range"


def test_reachability_cache_invalidates_on_add_modify_delete(tmp_path: Path) -> None:
    repo = _seed_mini_repo(tmp_path / "mini_repo")
    gate = REPO_ROOT / "scripts" / "reachability_gate.py"

    def _run(*extra: str) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(gate), "--repo-root", str(repo), "--json", *extra],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    # Seed cache cleanly
    r1 = _run()
    assert r1["unreachable_modules"] == []
    cache_file = repo / ".ops" / "cache" / "reachability_graph_v1.json"
    assert cache_file.is_file()

    # Add unimported orphan module -> must be detected immediately
    orphan = repo / "fractalpus" / "orphan_mod.py"
    orphan.write_text("ORPHAN = True\n", encoding="utf-8")
    r2 = _run()
    assert r2["unreachable_modules"] == ["fractalpus/orphan_mod.py"]

    # Modify cli.py to import orphan -> must become reachable immediately
    cli = repo / "fractalpus" / "cli.py"
    new_mtime_ns = time.time_ns() + 2_000_000_000
    cli.write_text(
        "import fractalpus\nfrom fractalpus.helper import VALUE\nfrom fractalpus.orphan_mod import ORPHAN\n",
        encoding="utf-8",
    )
    os.utime(cli, ns=(new_mtime_ns, new_mtime_ns))
    r3 = _run()
    assert r3["unreachable_modules"] == []

    # Delete orphan_mod.py -> must prune deleted entry from cache
    orphan.unlink()
    cli.write_text("import fractalpus\nfrom fractalpus.helper import VALUE\n", encoding="utf-8")
    os.utime(cli, ns=(new_mtime_ns + 2_000_000_000, new_mtime_ns + 2_000_000_000))
    r4 = _run()
    assert r4["unreachable_modules"] == []
    cached_data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert cached_data["schema_version"] == 1
    assert "fractalpus/orphan_mod.py" not in cached_data["files"]


def test_reachability_warm_vs_nocache_parity_and_speed() -> None:
    gate = REPO_ROOT / "scripts" / "reachability_gate.py"

    def _run(*extra: str) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(gate), "--repo-root", str(REPO_ROOT), "--json", *extra],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    cold = _run("--no-cache")
    _ = _run()  # ensure warm cache exists
    warm = _run()
    assert warm["unreachable_modules"] == cold["unreachable_modules"]
    assert warm["entrypoints_count"] == cold["entrypoints_count"]
    assert warm["total_modules"] == cold["total_modules"]
    assert warm["elapsed_ms"] < 2000.0
