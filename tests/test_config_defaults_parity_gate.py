"""Behavioral-delta parity gate for Fractalpus default configuration (#3258)."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import config_loader  # noqa: E402


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _find_host_ops_config() -> Path | None:
    cand = REPO_ROOT / ".ops" / "fractalpus.json"
    if cand.is_file():
        return cand
    primary = config_loader.resolve_primary_repo_root(REPO_ROOT)
    if primary is not None:
        primary_cand = primary / ".ops" / "fractalpus.json"
        if primary_cand.is_file():
            return primary_cand
    return None


def test_plugin_defaults_pass_canonical_parity_and_host_ops_diff() -> None:
    default_cfg = _load_json(REPO_ROOT / "fractalpus.config.json")
    host_ops_path = _find_host_ops_config()
    ref_cfg = _load_json(host_ops_path) if host_ops_path is not None else None

    report = config_loader.check_config_defaults_parity(default_cfg, ref_cfg)
    assert report["ok"] is True, f"Config default drift detected: {report['drifts']}"
    assert report["drifts"] == []
    assert report["checked_keys"] >= len(config_loader.CANONICAL_DEFAULT_INVARIANTS)

    # Confirm public/repo-agnostic hygiene fields stay unpolluted.
    assert default_cfg["github"]["repo"] == ""
    assert default_cfg["antigravity_project_id"] == ""
    assert default_cfg["paths"]["worktree_root"] == ""
    assert default_cfg["paths"]["ops_runtime_dir"] == ""
    assert default_cfg["paths"]["shifts_dir"] == ""
    assert "standing_authority" not in default_cfg


def test_drift_gate_catches_stale_defaults_and_budget_caps(tmp_path: Path) -> None:
    base_cfg = _load_json(REPO_ROOT / "fractalpus.config.json")

    stale_cfg = copy.deepcopy(base_cfg)
    stale_cfg["embedded_llm"]["fast_provider_sort"] = "throughput"
    stale_cfg["embedded_llm"]["default_model"] = "deepseek/deepseek-v4.1-flash-1214"
    stale_cfg["embedded_llm"]["daily_budget_usd"] = 1.0
    stale_cfg["evolution"]["sleep_autophagy"] = True
    stale_cfg["shift_budgets"]["red_steps"] = 270
    stale_cfg["chief_of_staff"]["default_model_tier"] = "worker"

    stale_path = tmp_path / "fractalpus.config.json"
    stale_path.write_text(json.dumps(stale_cfg, indent=2), encoding="utf-8")
    loaded_stale = _load_json(stale_path)

    report = config_loader.check_config_defaults_parity(loaded_stale, base_cfg)
    assert report["ok"] is False
    drift_keys = {item["key"] for item in report["drifts"]}
    assert "embedded_llm.fast_provider_sort" in drift_keys
    assert "embedded_llm.default_model" in drift_keys
    assert "embedded_llm.daily_budget_usd" in drift_keys
    assert "evolution.sleep_autophagy" in drift_keys
    assert "shift_budgets.red_steps" in drift_keys
    assert "chief_of_staff.default_model_tier" in drift_keys


def test_drift_gate_catches_reference_mismatch_on_shared_non_excluded_key() -> None:
    base_cfg = _load_json(REPO_ROOT / "fractalpus.config.json")
    mutated = copy.deepcopy(base_cfg)
    mutated["models"]["peer_sniper"] = "stale-sniper-model"
    report = config_loader.check_config_defaults_parity(mutated, base_cfg)
    assert report["ok"] is False
    assert any(
        d["key"] == "models.peer_sniper" and d["kind"] == "reference_drift"
        for d in report["drifts"]
    )


def test_config_loader_cli_check_parity_flag_passes_on_clean_repo(
    capsys: Any,
) -> None:
    rc = config_loader.main(["--cwd", str(REPO_ROOT), "--check-parity", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["ok"] is True
    assert out["drifts"] == []
