"""Tests for fractalpus.organ_activation_audit (Rev 32 Runtime Organ-Wiring Audit).

Anti-TDD-Theater (Rev 30): exercises the real repository, deterministic config
fault-injection overrides, fake-repo missing-path/dormant cases, and a real
clean-tempdir `fractalpus init` invocation with zero mocking of init internals.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from fractalpus.organ_activation_audit import (
    ORGANS_REGISTRY,
    VERDICTS,
    format_human,
    main,
    run_organ_activation_audit,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

_EXPECTED_SUMMARY_KEYS = {
    "total",
    "active_live",
    "active_default",
    "shadow_only",
    "flag_gated",
    "bypassed",
    "half_wired",
    "dormant",
    "optional_unmerged",
    "failing",
}


def _healthy_config(
    *,
    adaptive_mode: str = "active",
    role_overrides: dict[str, str] | None = None,
    auto_transmission: bool = True,
    fanout_cap: int | None = None,
) -> dict[str, Any]:
    """Return a minimal healthy config satisfying Rev 28/29/32 audit rules."""
    return {
        "adaptive_routing": {"mode": adaptive_mode},
        "models": {"role_overrides": {} if role_overrides is None else role_overrides},
        "gear_state": {
            "default": "eco",
            "min_gear": "eco",
            "max_gear": "high",
            "auto_transmission": auto_transmission,
            "scopes": {},
        },
        "gears": {
            gear: {"fanout_cap": fanout_cap}
            for gear in ("eco", "cruise", "high", "overdrive")
        },
        "cul": {"enabled": True},
        "safety_rails": {
            "block_force_push": True,
            "block_no_verify": True,
            "block_direct_main_push": True,
            "block_rm_rf_worktree": True,
            "block_kill_by_name": True,
        },
        "shift_budgets": {
            "yellow_steps": 150,
            "red_steps": 200,
            "yellow_turns": 15,
            "red_turns": 20,
            "pcp_rotation_compactions": 1,
            "red_compactions": 2,
            "by_level": {
                "L0": {"yellow_turns": 50, "red_turns": 60},
                "L1": {"yellow_turns": 15, "red_turns": 20},
                "L2": {"yellow_turns": 15, "red_turns": 20},
                "L3": {"yellow_turns": 15, "red_turns": 20},
            },
        },
    }


def _organ_by_id(report: dict[str, Any], organ_id: str) -> dict[str, Any]:
    return next(o for o in report["organs"] if o["id"] == organ_id)


def test_real_repo_audit_schema_and_detects_real_findings() -> None:
    report = run_organ_activation_audit(repo_root=REPO_ROOT, include_downstream_init=False)

    assert report["schema_version"] == "1.0"
    assert report["command"] == "fractalpus.organ_activation_audit"
    assert report["summary"]["total"] == len(ORGANS_REGISTRY)
    assert _EXPECTED_SUMMARY_KEYS.issubset(report["summary"].keys())
    assert [o["id"] for o in report["organs"]] == [o["id"] for o in ORGANS_REGISTRY]
    assert report["ok"] is True
    assert report["exit_code"] == 0
    assert report["failing_organs"] == []

    for organ in report["organs"]:
        assert organ["verdict"] in VERDICTS
        assert set(organ["levels"].keys()) == {
            "l1_config_default_on",
            "l2_zero_flag_runtime",
            "l3_downstream_init",
            "l4_ops_receipts",
        }

    auto = _organ_by_id(report, "auto_transmission")
    assert auto["verdict"] in {"ACTIVE_LIVE", "ACTIVE_DEFAULT", "DORMANT"}

    exorcist = _organ_by_id(report, "exorcist")
    assert exorcist["verdict"] in {"ACTIVE_LIVE", "ACTIVE_DEFAULT", "DORMANT"}

    rendered = format_human(report)
    assert isinstance(rendered, str) and rendered.strip()


def test_fault_injection_shadow_mode_fails_shadow_only() -> None:
    shadow_cfg = _healthy_config(adaptive_mode="shadow")
    report = run_organ_activation_audit(
        repo_root=REPO_ROOT,
        include_downstream_init=False,
        organ_ids=["auto_transmission"],
        shipped_config_override=copy.deepcopy(shadow_cfg),
        config_override=shadow_cfg,
    )

    auto = _organ_by_id(report, "auto_transmission")
    assert auto["verdict"] == "SHADOW_ONLY"
    assert report["ok"] is False
    assert report["exit_code"] == 1


def test_fault_injection_role_override_l1_to_worker_fails_bypassed() -> None:
    bypass_cfg = _healthy_config(
        adaptive_mode="active",
        role_overrides={"chief_of_staff": "worker"},
    )
    report = run_organ_activation_audit(
        repo_root=REPO_ROOT,
        include_downstream_init=False,
        organ_ids=["auto_transmission"],
        shipped_config_override=copy.deepcopy(bypass_cfg),
        config_override=bypass_cfg,
    )

    auto = _organ_by_id(report, "auto_transmission")
    assert auto["verdict"] == "BYPASSED"
    assert report["ok"] is False
    assert report["exit_code"] == 1


def test_fault_injection_missing_default_path_fails_half_wired(tmp_path: Path) -> None:
    # Minimal fake repo missing fractalpus/specialization_selector.py and scripts/org_bus.py
    (tmp_path / "fractalpus").mkdir(parents=True)
    (tmp_path / "scripts").mkdir(parents=True)
    (tmp_path / "scripts" / "org_bus.py").write_text("# stub without selector\n", encoding="utf-8")

    healthy = _healthy_config()
    report = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        organ_ids=["specialization_overlays"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=healthy,
    )

    spec = _organ_by_id(report, "specialization_overlays")
    assert spec["verdict"] == "HALF_WIRED"
    assert report["ok"] is False
    assert report["exit_code"] == 1


def test_dormant_warns_default_fails_strict_live(tmp_path: Path) -> None:
    # Repo with smartscripts runtime present, non-empty routing_ledger (not fresh),
    # and empty .ops/smartscripts/ (no receipts for smartscripts_cerebellum).
    (tmp_path / "fractalpus" / "smartscripts").mkdir(parents=True)
    (tmp_path / "fractalpus" / "smartscripts" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "fractalpus" / "doctor.py").write_text(
        'CHECK_IDS = ("smartscripts",)\n', encoding="utf-8"
    )
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "routing_ledger.jsonl").write_text('{"event": "route"}\n', encoding="utf-8")
    (ops_dir / "smartscripts").mkdir()

    healthy = _healthy_config()

    default_report = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        strict_live=False,
        organ_ids=["smartscripts_cerebellum"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=healthy,
    )
    assert _organ_by_id(default_report, "smartscripts_cerebellum")["verdict"] == "DORMANT"
    assert default_report["ok"] is True
    assert default_report["exit_code"] == 0

    strict_report = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        strict_live=True,
        organ_ids=["smartscripts_cerebellum"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=healthy,
    )
    assert _organ_by_id(strict_report, "smartscripts_cerebellum")["verdict"] == "DORMANT"
    assert strict_report["ok"] is False
    assert strict_report["exit_code"] == 1


def test_all_healthy_active_default_and_active_live(tmp_path: Path) -> None:
    healthy = _healthy_config()

    default_report = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        organ_ids=["auto_transmission"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=copy.deepcopy(healthy),
    )
    assert _organ_by_id(default_report, "auto_transmission")["verdict"] == "ACTIVE_DEFAULT"
    assert default_report["ok"] is True
    assert default_report["exit_code"] == 0

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "routing_ledger.jsonl").write_text('{"event": "route"}\n', encoding="utf-8")

    live_report = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        organ_ids=["auto_transmission"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=copy.deepcopy(healthy),
    )
    assert _organ_by_id(live_report, "auto_transmission")["verdict"] == "ACTIVE_LIVE"
    assert live_report["ok"] is True
    assert live_report["exit_code"] == 0


def test_clean_tempdir_downstream_init_activation(tmp_path: Path) -> None:
    healthy = _healthy_config()
    report = run_organ_activation_audit(
        repo_root=tmp_path,
        organ_ids=["auto_transmission"],
        include_downstream_init=True,
        shipped_config_override=copy.deepcopy(healthy),
        config_override=healthy,
    )

    assert report["summary"]["total"] == 1
    auto = _organ_by_id(report, "auto_transmission")
    l3 = auto["levels"]["l3_downstream_init"]
    assert l3["status"] in {"pass", "fail"}
    assert l3["detail"]
    if l3["status"] == "fail":
        assert l3["evidence"].get("shadow_issues") or l3["evidence"].get("bypass_issues")


def test_cli_json_flag_and_organ_filter(capsys: Any) -> None:
    rc = main(["--repo", str(REPO_ROOT), "--no-init", "--organ", "exorcist", "--json"])
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["summary"]["total"] == 1
    assert payload["organs"][0]["id"] == "exorcist"
    assert payload["organs"][0]["verdict"] in {"ACTIVE_LIVE", "ACTIVE_DEFAULT", "DORMANT"}


def test_audit_is_read_only_on_fresh_initialized_repo(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(json.dumps(_healthy_config()), encoding="utf-8")

    run_organ_activation_audit(repo_root=tmp_path, include_downstream_init=False)

    for forbidden in (
        "routing_ledger.jsonl",
        "jev_receipts.jsonl",
        "jev_receipts.jsonl.lock",
        "budget_ledger.db",
    ):
        assert not (ops_dir / forbidden).exists(), f"audit unexpectedly created {forbidden}"


def test_doctor_organ_runtime_activation_skips_malformed_local_config(tmp_path: Path) -> None:
    from fractalpus.doctor import _check_organ_runtime_activation

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(json.dumps(_healthy_config()), encoding="utf-8")
    (ops_dir / "fractalpus.local.json").write_text("{not-valid-json", encoding="utf-8")

    result = _check_organ_runtime_activation(tmp_path, {})

    assert result["status"] == "ok"
    assert result["severity"] == "INFO"
    assert result["evidence"].get("skipped") is True
    assert result["evidence"].get("reason") == "invalid_config_json"
