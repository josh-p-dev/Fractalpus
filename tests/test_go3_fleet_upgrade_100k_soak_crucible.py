"""Behavioral tests for GO-3 #9175 100K-node fleet upgrade soak crucible."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from fractalpus.crucibles import fleet_upgrade_100k_soak_crucible as soak_mod
from fractalpus.crucibles.fleet_upgrade_100k_soak_crucible import (
    DEFAULT_SOAK_NODE_COUNT,
    DEFAULT_SOAK_REPOS,
    SHA384_HEX_LENGTH,
    UpgradeNodeEvent,
    is_valid_sha384_hex,
    parse_semver_tuple,
    run_fleet_upgrade_100k_soak_crucible,
    verify_soak_receipt_digest,
    verify_upgrade_event_stream,
)
from fractalpus.crucibles.multi_repo_upgrade_convergence_crucible import (
    build_release_artifact,
)

FIXED_TS = "2027-01-01T00:00:00Z"


def test_100k_clean_convergence_deterministic_and_bounded_memory() -> None:
    result_mem = run_fleet_upgrade_100k_soak_crucible(
        node_count=DEFAULT_SOAK_NODE_COUNT,
        measure_memory=True,
        generated_utc=FIXED_TS,
    )
    result_a = run_fleet_upgrade_100k_soak_crucible(
        node_count=DEFAULT_SOAK_NODE_COUNT,
        measure_memory=False,
        generated_utc=FIXED_TS,
    )
    result_b = run_fleet_upgrade_100k_soak_crucible(
        node_count=DEFAULT_SOAK_NODE_COUNT,
        measure_memory=False,
        generated_utc=FIXED_TS,
    )

    assert result_mem.converged is True
    assert result_mem.total_nodes == DEFAULT_SOAK_NODE_COUNT
    assert result_mem.processed_nodes == DEFAULT_SOAK_NODE_COUNT
    assert result_mem.converged_nodes == DEFAULT_SOAK_NODE_COUNT
    assert result_mem.failed_nodes == 0
    assert result_mem.downgrade_fault_count == 0
    assert result_mem.digest_fault_count == 0
    assert result_mem.invalid_fault_count == 0
    assert result_mem.first_downgrade_fault is None
    assert result_mem.first_digest_fault is None
    assert result_mem.first_invalid_fault is None
    assert result_mem.blocking_reasons == ()
    assert result_mem.platforms_covered == ("darwin", "linux", "win32")
    assert result_mem.rings_covered == ("canary", "early", "general")
    assert result_mem.stream_window_objects == 1
    assert result_mem.tracked_repos == len(DEFAULT_SOAK_REPOS)

    expected_per_repo = DEFAULT_SOAK_NODE_COUNT // len(DEFAULT_SOAK_REPOS)
    for repo in DEFAULT_SOAK_REPOS:
        repo_summary = result_mem.per_repo_summary[repo]
        assert repo_summary["node_count"] == expected_per_repo
        assert repo_summary["converged_count"] == expected_per_repo
        assert repo_summary["downgrade_count"] == 0
        assert repo_summary["digest_mismatch_count"] == 0
        assert repo_summary["invalid_event_count"] == 0
        assert repo_summary["high_water_version"] == "2.0.0"

    assert is_valid_sha384_hex(result_mem.rolling_provenance_sha384)
    assert len(result_mem.rolling_provenance_sha384) == SHA384_HEX_LENGTH
    assert result_mem.rolling_provenance_sha384 == result_a.rolling_provenance_sha384
    assert result_a.rolling_provenance_sha384 == result_b.rolling_provenance_sha384
    assert result_a.summary_sha384 == result_b.summary_sha384

    for res in (result_mem, result_a, result_b):
        assert verify_soak_receipt_digest(res.to_dict()) is True

    receipt = result_mem.to_dict()
    tampered_receipt = dict(receipt)
    tampered_receipt["converged_nodes"] = receipt["converged_nodes"] - 1
    assert verify_soak_receipt_digest(tampered_receipt) is False

    assert 0 < result_mem.peak_traced_bytes < 2 * 1024 * 1024


def test_injected_version_downgrade_detected_fail_closed() -> None:
    result = run_fleet_upgrade_100k_soak_crucible(
        node_count=100,
        inject_downgrade_at_index=17,
        inject_downgrade_indices=(42,),
        inject_downgrade_version="0.9.5",
        generated_utc=FIXED_TS,
    )
    assert result.converged is False
    assert result.downgrade_fault_count == 2
    assert result.failed_nodes == 2
    assert result.first_downgrade_fault is not None
    assert result.first_downgrade_fault.index == 17
    assert result.first_downgrade_fault.target_version == "0.9.5"
    assert any("downgrade" in r.lower() for r in result.blocking_reasons)


def test_cross_stream_repo_high_water_regression_detected() -> None:
    artifact_v2 = build_release_artifact("2.0.0")
    artifact_v15 = build_release_artifact("1.5.0")
    events = [
        UpgradeNodeEvent(
            index=0,
            node_id="repo-alpha-win32-canary-000000",
            repo="repo-alpha",
            platform="win32",
            ring="canary",
            previous_version="1.0.0",
            target_version="2.0.0",
            artifact_sha384=artifact_v2.sha384_hex,
            expected_sha384=artifact_v2.sha384_hex,
        ),
        UpgradeNodeEvent(
            index=1,
            node_id="repo-alpha-linux-canary-000001",
            repo="repo-alpha",
            platform="linux",
            ring="canary",
            previous_version="1.0.0",
            target_version="1.5.0",
            artifact_sha384=artifact_v15.sha384_hex,
            expected_sha384=artifact_v15.sha384_hex,
        ),
    ]
    result = verify_upgrade_event_stream(
        events,
        repos=("repo-alpha",),
        artifact=artifact_v2,
        generated_utc=FIXED_TS,
    )
    assert result.converged is False
    assert result.downgrade_fault_count == 1
    assert result.first_downgrade_fault is not None
    assert result.first_downgrade_fault.index == 1
    assert "high-water" in result.first_downgrade_fault.detail


def test_tampered_sha384_provenance_digest_rejected() -> None:
    result = run_fleet_upgrade_100k_soak_crucible(
        node_count=100,
        inject_tampered_digest_at_index=25,
        inject_tampered_digest_indices=(88,),
        generated_utc=FIXED_TS,
    )
    assert result.converged is False
    assert result.digest_fault_count == 2
    assert result.failed_nodes == 2
    assert result.first_digest_fault is not None
    assert result.first_digest_fault.index == 25
    assert any("sha-384" in r.lower() for r in result.blocking_reasons)


def test_invalid_event_metadata_rejected_fail_closed() -> None:
    artifact = build_release_artifact("2.0.0")
    events = [
        UpgradeNodeEvent(
            index=0,
            node_id="bad-platform",
            repo="repo-alpha",
            platform="solaris",
            ring="canary",
            previous_version="1.0.0",
            target_version="2.0.0",
            artifact_sha384=artifact.sha384_hex,
            expected_sha384=artifact.sha384_hex,
        ),
        UpgradeNodeEvent(
            index=1,
            node_id="bad-ring",
            repo="repo-alpha",
            platform="linux",
            ring="experimental",
            previous_version="1.0.0",
            target_version="2.0.0",
            artifact_sha384=artifact.sha384_hex,
            expected_sha384=artifact.sha384_hex,
        ),
        UpgradeNodeEvent(
            index=2,
            node_id="bad-semver",
            repo="repo-alpha",
            platform="linux",
            ring="canary",
            previous_version="1.0",
            target_version="2.0.0",
            artifact_sha384=artifact.sha384_hex,
            expected_sha384=artifact.sha384_hex,
        ),
        UpgradeNodeEvent(
            index=3,
            node_id="bad-digest",
            repo="repo-alpha",
            platform="linux",
            ring="canary",
            previous_version="1.0.0",
            target_version="2.0.0",
            artifact_sha384="not-a-hex-digest",
            expected_sha384=artifact.sha384_hex,
        ),
    ]
    result = verify_upgrade_event_stream(
        events,
        repos=("repo-alpha",),
        artifact=artifact,
        generated_utc=FIXED_TS,
    )
    assert result.converged is False
    assert result.invalid_fault_count == 4
    assert result.failed_nodes == 4
    assert result.first_invalid_fault is not None
    assert result.first_invalid_fault.index == 0


def test_parse_semver_tuple_validation() -> None:
    assert parse_semver_tuple("0.0.0") == (0, 0, 0)
    assert parse_semver_tuple("1.2.3") == (1, 2, 3)
    assert parse_semver_tuple(" 10.20.30 ") == (10, 20, 30)

    for bad in ("", "1.2", "1.2.3.4", "1.a.3", "-1.0.0", "v1.2.3", "1..3"):
        with pytest.raises(ValueError):
            parse_semver_tuple(bad)


def test_no_utc_import_no_invented_caps_and_no_eta_fields() -> None:
    source_path = Path(soak_mod.__file__)
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "datetime":
            imported = {alias.name for alias in node.names}
            assert "UTC" not in imported

    for forbidden_cap in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "clamp_"):
        assert forbidden_cap not in source

    result = run_fleet_upgrade_100k_soak_crucible(node_count=10, generated_utc=FIXED_TS)
    payload = result.to_dict()

    def _collect_field_keys(obj: object, acc: set[str], *, parent_key: str = "") -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                key_str = str(k).lower()
                if parent_key != "per_repo_summary":
                    acc.add(key_str)
                _collect_field_keys(v, acc, parent_key=key_str)
        elif isinstance(obj, list):
            for item in obj:
                _collect_field_keys(item, acc, parent_key=parent_key)

    keys: set[str] = set()
    _collect_field_keys(payload, keys)
    for forbidden_eta in ("eta", "estimated_time", "remaining_seconds"):
        assert all(forbidden_eta not in key for key in keys)
