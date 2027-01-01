"""Behavioral tests for WU-3 (#7307): monotonic version guard, activation receipts,
upgrade chaos crucible, and fleet pack-heal 3-Gear depot:// SmartScript hooks.
"""

from __future__ import annotations

from pathlib import Path

from fractalpus.commands.fleet_pack_heal_cmd import (
    DEPOT_CI_FAILURE_TRIAGE_URI,
    DEPOT_HYGIENE_SCRUBBER_URI,
    run_depot_3gear_hooks,
)
from fractalpus.upgrade_cells.activation_receipt import (
    build_activation_receipt,
    compute_receipt_digest,
    read_activation_receipt,
    verify_activation_receipt,
    write_activation_receipts,
)
from fractalpus.upgrade_cells.monotonic_guard import (
    evaluate_version_progression,
    parse_semver_tuple,
)
from fractalpus.upgrade_cells.upgrade_chaos_crucible import (
    ALL_SCENARIOS,
    SCENARIO_DOWNGRADE_ATTEMPT,
    SCENARIO_STALE_STATE,
    run_downgrade_attempt_scenario,
    run_stale_state_recovery_scenario,
    run_upgrade_chaos_crucible,
)


def test_activation_receipt_roundtrip_and_tamper_detection(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"

    receipt = build_activation_receipt(
        activated_version="1.2.3",
        activated_commit_sha="abcdef1234567890",
        python_site_packages={},
        plugin_json_version="1.2.3",
        native_binary_sha256="deadbeef",
        recycled_mcp_pids=[],
        activated_utc="2026-12-31T00:00:00Z",
    )
    assert receipt["receipt_sha256"] == compute_receipt_digest(receipt)
    check = verify_activation_receipt(receipt)
    assert check["ok"] is True
    assert check["errors"] == []

    written = write_activation_receipts(receipt, repo_root=repo_root, plugins_dir=plugins_dir)
    assert "repo_receipt" in written
    assert "plugin_receipt" in written

    loaded = read_activation_receipt(repo_root=repo_root, plugins_dir=plugins_dir)
    assert loaded is not None
    assert loaded["activated_version"] == "1.2.3"
    assert verify_activation_receipt(loaded)["ok"] is True

    tampered = dict(loaded)
    tampered["activated_version"] = "1.2.4"
    tampered_check = verify_activation_receipt(tampered)
    assert tampered_check["ok"] is False
    assert any("receipt_sha256" in err for err in tampered_check["errors"])


def test_monotonic_version_progression_rejects_downgrade() -> None:
    assert parse_semver_tuple("v2.1.0") == (2, 1, 0)
    assert parse_semver_tuple("2.1.0-rc1") == (2, 1, 0)
    assert parse_semver_tuple("not-a-version") is None

    downgrade = evaluate_version_progression("2.1.0", "2.0.9")
    assert downgrade["allow"] is False
    assert downgrade["is_downgrade"] is True
    assert downgrade["decision"] == "reject_downgrade"

    override = evaluate_version_progression("2.1.0", "2.0.9", exact_tag=True)
    assert override["allow"] is True
    assert override["decision"] == "exact_tag_override"

    same = evaluate_version_progression("2.1.0", "v2.1.0")
    assert same["allow"] is True
    assert same["decision"] == "no_op_same_version"

    upgrade = evaluate_version_progression("2.1.0", "2.2.0")
    assert upgrade["allow"] is True
    assert upgrade["decision"] == "allow_upgrade"

    bad = evaluate_version_progression("2.1.0", "latest")
    assert bad["allow"] is False
    assert bad["decision"] == "block_unparseable_version"


def test_upgrade_chaos_crucible_all_scenarios(tmp_path: Path) -> None:
    assert SCENARIO_STALE_STATE in ALL_SCENARIOS
    assert SCENARIO_DOWNGRADE_ATTEMPT in ALL_SCENARIOS

    stale = run_stale_state_recovery_scenario(tmp_path / "stale")
    assert stale["ok"] is True
    assert stale["prior_state_intact"] is True
    assert stale["retry_converged"] is True
    assert stale["receipt"]["stale_detected"] is True
    assert stale["receipt"]["staging_cleaned"] is True

    downgrade = run_downgrade_attempt_scenario(tmp_path / "downgrade")
    assert downgrade["ok"] is True
    assert downgrade["prior_state_intact"] is True
    assert downgrade["retry_converged"] is True
    assert downgrade["receipt"]["downgrade_rejected"] is True

    report = run_upgrade_chaos_crucible()
    assert report["ok"] is True
    assert report["scenarios_failed"] == 0
    assert report["total_nul_files"] == 0
    assert report["scenarios_passed"] == len(ALL_SCENARIOS)


def test_fleet_pack_heal_depot_3gear_hooks_offline_honesty(tmp_path: Path) -> None:
    result = run_depot_3gear_hooks(tmp_path)
    assert result["ok"] is True
    assert result["hook_count"] == 2
    by_uri = {item["uri"]: item for item in result["hooks"]}
    assert DEPOT_HYGIENE_SCRUBBER_URI in by_uri
    assert DEPOT_CI_FAILURE_TRIAGE_URI in by_uri
    for uri, item in by_uri.items():
        assert item["s0_status"] == "ok", uri
        assert item["s1_model"] == "jev-1.16.0"
        assert item["s1_executed_locally"] is False
        assert item["s2_model"] == "deepseek-v4.1-flash-1214:floor"
        assert item["s2_executed_locally"] is False
        assert item["mode"] == "offline_s0_only"

    missing = run_depot_3gear_hooks(tmp_path / "does-not-exist")
    assert missing["ok"] is False
