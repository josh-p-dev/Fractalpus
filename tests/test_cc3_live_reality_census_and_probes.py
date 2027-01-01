"""Tests for the 10-check Live Reality Census CLI and cured L4 organ probes (#8326)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from fractalpus.commands import discover_commands
from fractalpus.organ_probes._common import OrganProbeContext
from fractalpus.organ_probes.inject_filter_probe import audit_inject_filter_s0
from fractalpus.organ_probes.smartscripts_cerebellum import (
    audit_smartscripts_cerebellum,
)
from fractalpus.vitals.live_reality_census import run_live_reality_census

EXPECTED_CHECK_IDS = {
    "wheel_subpackage_parity",
    "autopilot_liveness",
    "overlay_coverage",
    "routing_ledger_samples",
    "pending_pre_invocation_notices_size",
    "zero_hidden_enable_dead_switches",
    "zero_unresolved_module_not_found",
    "capability_ledger_verification",
    "smartscript_version_bloat",
    "zero_utf8_bom_json",
}


def _check_by_id(report: dict, check_id: str) -> dict:
    for item in report["checks"]:
        if item["id"] == check_id:
            return item
    raise AssertionError(f"Missing check id: {check_id}")


def test_cli_census_json_emits_all_ten_checks() -> None:
    assert "census" in discover_commands()
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "census", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    ids = {c["id"] for c in payload["checks"]}
    assert ids == EXPECTED_CHECK_IDS
    assert len(payload["checks"]) == 10
    assert "passed" in payload and "failed" in payload and "warnings" in payload
    assert "overall_ok" in payload and "generated_at" in payload


def test_cli_census_strict_exits_nonzero_on_failure(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "autopilot_daemon.json").write_text(json.dumps({"tick_count": 0}), encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "census", "--strict", "--repo-root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0


def test_census_check_1_wheel_subpackage_parity_catches_missing_init(tmp_path: Path) -> None:
    pkg = tmp_path / "fractalpus"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    missing = pkg / "orphan_sub"
    missing.mkdir()
    (missing / "mod.py").write_text("X = 1\n", encoding="utf-8")

    chk = _check_by_id(run_live_reality_census(tmp_path), "wheel_subpackage_parity")
    assert chk["status"] == "fail"


def test_census_check_2_autopilot_liveness_catches_zero_ticks(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "autopilot_daemon.json").write_text(json.dumps({"tick_count": 0}), encoding="utf-8")

    chk = _check_by_id(run_live_reality_census(tmp_path), "autopilot_liveness")
    assert chk["status"] == "fail"


def test_census_check_3_overlay_coverage_catches_empty_overlay_id(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "routing_ledger.jsonl").write_text(
        json.dumps({"overlay_id": ""}) + "\n",
        encoding="utf-8",
    )

    chk = _check_by_id(run_live_reality_census(tmp_path), "overlay_coverage")
    assert chk["status"] == "fail"


def test_census_check_4_routing_ledger_samples_catches_empty_ledger(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "routing_ledger.jsonl").write_text("", encoding="utf-8")

    chk = _check_by_id(run_live_reality_census(tmp_path), "routing_ledger_samples")
    assert chk["status"] == "fail"


def test_census_check_5_pending_notices_size_catches_bloat(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "pending_pre_invocation_notices.jsonl").write_bytes(b"a" * (1_048_576 + 16))

    chk = _check_by_id(run_live_reality_census(tmp_path), "pending_pre_invocation_notices_size")
    assert chk["status"] == "fail"


def test_census_check_6_hidden_enable_dead_switches_catches_flag(tmp_path: Path) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "session_start.py").write_text(
        'FLAG = "FRACTALPUS_ENABLE_LIVE_CONSENT_MEMORY"\n',
        encoding="utf-8",
    )

    chk = _check_by_id(run_live_reality_census(tmp_path), "zero_hidden_enable_dead_switches")
    assert chk["status"] == "fail"


def test_census_check_7_unresolved_module_not_found_catches_error(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "degraded_organs.jsonl").write_text(
        json.dumps({"error": "ModuleNotFoundError: No module named 'foo'", "resolved": False}) + "\n",
        encoding="utf-8",
    )

    chk = _check_by_id(run_live_reality_census(tmp_path), "zero_unresolved_module_not_found")
    assert chk["status"] == "fail"


def test_census_check_8_capability_ledger_catches_zero_verified(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "capability_ledger.jsonl").write_text(
        json.dumps({"capability": "demo", "verified": False, "status": "pending"}) + "\n",
        encoding="utf-8",
    )

    chk = _check_by_id(run_live_reality_census(tmp_path), "capability_ledger_verification")
    assert chk["status"] == "fail"


def test_census_check_9_smartscript_version_bloat_catches_duplicates(tmp_path: Path) -> None:
    ss = tmp_path / ".ops" / "smartscripts"
    ss.mkdir(parents=True)
    for ver in (1, 2, 3, 4):
        (ss / f"deploy_v{ver}.json").write_text("{}", encoding="utf-8")

    chk = _check_by_id(run_live_reality_census(tmp_path), "smartscript_version_bloat")
    assert chk["status"] == "fail"


def test_census_check_10_utf8_bom_json_catches_bom(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "state.json").write_bytes(b"\xef\xbb\xbf{}")

    chk = _check_by_id(run_live_reality_census(tmp_path), "zero_utf8_bom_json")
    assert chk["status"] == "fail"


def test_inject_filter_probe_never_fabricates_l4_from_smoke(tmp_path: Path) -> None:
    mod_file = tmp_path / "fractalpus" / "security" / "native_firewall_bridge.py"
    mod_file.parent.mkdir(parents=True)
    mod_file.write_text("# stub\n", encoding="utf-8")

    ctx = OrganProbeContext(
        spec={"id": "inject_filter_s0", "name": "Inject Filter S0", "required": False, "optional_until_merged": True},
        repo_root=tmp_path,
        package_root=tmp_path,
        shipped_cfg={},
        active_cfg={},
        init_res={"status": "pass", "detail": "ok", "evidence": {}},
        has_prior_waves=True,
    )
    with patch(
        "fractalpus.organ_probes.inject_filter_probe._run_inject_filter_runtime_smoke",
        return_value=(True, "smoke ok", {"backend": "test"}),
    ):
        result = audit_inject_filter_s0(ctx)

    assert result["levels"]["l4_ops_receipts"]["status"] != "pass"
    assert result["levels"]["l4_ops_receipts"]["status"] == "missing"


def test_smartscripts_cerebellum_probe_requires_valid_exec_receipts(tmp_path: Path) -> None:
    rt = tmp_path / "fractalpus" / "smartscripts" / "runtime.py"
    rt.parent.mkdir(parents=True)
    rt.write_text("# stub\n", encoding="utf-8")
    doc = tmp_path / "fractalpus" / "doctor.py"
    doc.write_text("# smartscript\n", encoding="utf-8")

    ss_dir = tmp_path / ".ops" / "smartscripts"
    ss_dir.mkdir(parents=True)
    (ss_dir / "notes.txt").write_text("non-empty but not an exec receipt", encoding="utf-8")

    ctx = OrganProbeContext(
        spec={"id": "smartscripts_cerebellum", "name": "SmartScripts", "required": True, "optional_until_merged": False},
        repo_root=tmp_path,
        package_root=tmp_path,
        shipped_cfg={},
        active_cfg={},
        init_res={"status": "pass", "detail": "ok", "evidence": {}},
        has_prior_waves=True,
    )
    with patch(
        "fractalpus.organ_probes.smartscripts_cerebellum._run_smartscripts_runtime_smoke",
        return_value=(True, "smoke ok", {}),
    ):
        missing_res = audit_smartscripts_cerebellum(ctx)
    assert missing_res["levels"]["l4_ops_receipts"]["status"] == "missing"

    (ss_dir / "exec_receipts.jsonl").write_text(
        json.dumps({"skill": "ci-unblock", "status": "ok", "exit_code": 0}) + "\n",
        encoding="utf-8",
    )
    with patch(
        "fractalpus.organ_probes.smartscripts_cerebellum._run_smartscripts_runtime_smoke",
        return_value=(True, "smoke ok", {}),
    ):
        pass_res = audit_smartscripts_cerebellum(ctx)
    assert pass_res["levels"]["l4_ops_receipts"]["status"] == "pass"
