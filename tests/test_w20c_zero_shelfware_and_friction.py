"""Regression tests for W20C zero-shelfware and friction fixes."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
if str(REPO_ROOT / "hooks") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "hooks"))


# ---------------------------------------------------------------------------
# (a) fleet_ops.py: FreshnessGate + stale/in-progress CI on new SHA
# ---------------------------------------------------------------------------

def test_fleet_merge_validate_ci_freshness_gate_blocks_stale_sha(tmp_path: Path) -> None:
    from fractalpus.smartscripts.fleet_ops import _fleet_merge_validate_ci

    status_file = tmp_path / "ci_status.json"
    status_file.write_text(json.dumps({"ci_green": True}), encoding="utf-8")
    actual_sha = hashlib.sha256(status_file.read_bytes()).hexdigest()

    stale = _fleet_merge_validate_ci(
        repo_root=str(tmp_path),
        pr_number=101,
        ci_status_file=str(status_file),
        expected_ci_status_sha256="0" * 64,
        dry_run=True,
    )
    assert stale["exit_code"] == 1
    assert stale["ci_green"] is False
    assert "freshness check failed" in stale["error"]

    fresh = _fleet_merge_validate_ci(
        repo_root=str(tmp_path),
        pr_number=101,
        ci_status_file=str(status_file),
        expected_ci_status_sha256=actual_sha,
        dry_run=True,
    )
    assert fresh["exit_code"] == 0
    assert fresh["ci_green"] is True


def test_fleet_check_pr_ci_and_head_blocks_drift_and_in_progress(tmp_path: Path) -> None:
    from fractalpus.smartscripts.fleet_ops import _check_pr_ci_and_head

    # 1. headRefOid drift blocks
    drift_payload = json.dumps({
        "headRefOid": "deadbeef" * 5,
        "statusCheckRollup": [
            {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
    })
    with mock.patch("fractalpus.smartscripts.fleet_ops._run_cmd", return_value=(0, drift_payload, "")):
        err, _ = _check_pr_ci_and_head(tmp_path, 42, expected_head_sha="cafebabe" * 5)
    assert err is not None
    assert err["exit_code"] == 1
    assert err["ci_green"] is False
    assert "headRefOid" in err["error"] or "drift" in err["error"].lower()

    # 2. IN_PROGRESS check blocks even on matching SHA
    in_progress_payload = json.dumps({
        "headRefOid": "cafebabe" * 5,
        "statusCheckRollup": [
            {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "unit", "status": "IN_PROGRESS", "conclusion": ""},
        ],
    })
    with mock.patch("fractalpus.smartscripts.fleet_ops._run_cmd", return_value=(0, in_progress_payload, "")):
        err, _ = _check_pr_ci_and_head(tmp_path, 42, expected_head_sha="cafebabe" * 5)
    assert err is not None
    assert err["exit_code"] == 1
    assert err["ci_green"] is False
    assert "stale_or_failing_ci_check" in err["error"]

    # 3. All COMPLETED with SUCCESS/SKIPPED/NEUTRAL passes
    green_payload = json.dumps({
        "headRefOid": "cafebabe" * 5,
        "statusCheckRollup": [
            {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "optional", "status": "COMPLETED", "conclusion": "SKIPPED"},
            {"name": "info", "status": "COMPLETED", "conclusion": "NEUTRAL"},
        ],
    })
    with mock.patch("fractalpus.smartscripts.fleet_ops._run_cmd", return_value=(0, green_payload, "")):
        err, oid = _check_pr_ci_and_head(tmp_path, 42, expected_head_sha="cafebabe" * 5)
    assert err is None
    assert oid == "cafebabe" * 5


# ---------------------------------------------------------------------------
# (b) org_bus.py: --include-done-active + non-UUID target warning
# ---------------------------------------------------------------------------

def test_org_bus_get_conv_state_archived_and_rebind_include_done_active(tmp_path: Path) -> None:
    import org_bus

    with mock.patch.object(
        org_bus,
        "call_cs",
        return_value={
            "conversation": {
                "state": {"runState": "RUN_STATE_RUNNING"},
                "annotations": {"archived": True},
            }
        },
    ):
        assert org_bus.get_conv_state("11111111-1111-1111-1111-111111111111") == "ARCHIVED"

    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True)
    child_cid = "22222222-2222-2222-2222-222222222222"
    (shifts_dir / "l3-worker.DONE.json").write_text(
        json.dumps({"conversation_id": child_cid, "slot": "l3-worker"}),
        encoding="utf-8",
    )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "conversations": [
                    {
                        "slot": "l3-worker",
                        "conversation_id": child_cid,
                        "parent_cid": "11111111-1111-1111-1111-111111111111",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    with mock.patch.object(org_bus, "get_conv_state", return_value="RUNNING"), \
         mock.patch.object(org_bus, "_check_matching_done_sentinel", return_value=(True, "done_sentinel")), \
         mock.patch.object(org_bus, "send_conversation_message", return_value=(True, None, [])):
        res_include, _ = org_bus.rebind_children(
            manifest_path=manifest_path,
            new_parent_cid="33333333-3333-3333-3333-333333333333",
            dry_run=True,
            only_live=True,
            include_done_active=True,
            shifts_dir=str(shifts_dir),
            repo_root=str(tmp_path),
        )
        assert len(res_include.get("rebound", [])) == 1
        assert res_include["rebound"][0]["slot"] == "l3-worker"


def test_org_bus_non_uuid_cid_emits_warning() -> None:
    import org_bus

    msg = org_bus._warn_non_uuid_cid("l3-slot-name", context="test_ctx")
    assert msg is not None
    assert "non-UUID" in msg
    assert "l3-slot-name" in msg
    assert org_bus._warn_non_uuid_cid("11111111-1111-1111-1111-111111111111") is None


# ---------------------------------------------------------------------------
# (c) guard_universal_safety.py: read-only inspection vs real kill-by-name
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "cmd",
    [
        "Select-String -Path hooks\\guard_universal_safety.py -Pattern 'pkill|killall|taskkill /im|Stop-Process -Name'",
        "grep -rn 'pkill' hooks/",
        "rg 'Stop-Process -Name' hooks/",
        "git diff HEAD -- hooks/guard_universal_safety.py",
    ],
)
def test_guard_universal_safety_allows_readonly_kill_regex(cmd: str) -> None:
    from guard_universal_safety import evaluate_command

    result = evaluate_command(cmd)
    assert result.get("decision") != "deny", f"Expected allow for read-only command: {cmd}, got {result}"


@pytest.mark.parametrize(
    "cmd",
    [
        "pkill -f python",
        "killall node",
        "taskkill /im python.exe /f",
        "Stop-Process -Name python -Force",
    ],
)
def test_guard_universal_safety_blocks_real_kill_by_name(cmd: str) -> None:
    from guard_universal_safety import evaluate_command

    result = evaluate_command(cmd)
    assert result.get("decision") == "deny", f"Expected deny for kill command: {cmd}, got {result}"


# ---------------------------------------------------------------------------
# (d) Live CLI --help checks
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "subcmd_args",
    [
        ["quorum", "--help"],
        ["cul", "cockpit-qa", "--help"],
        ["shadow-rsi", "--help"],
    ],
)
def test_fractalpus_cli_subcommands_help_live(subcmd_args: list[str]) -> None:
    cli_path = REPO_ROOT / "scripts" / "fractalpus_cli.py"
    proc = subprocess.run(
        [sys.executable, str(cli_path), *subcmd_args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0 and "No module named 'fractalpus.shadow_rsi_daemon'" in proc.stderr:
        pytest.skip("fractalpus.shadow_rsi_daemon not yet mounted in this worktree")
    assert proc.returncode == 0, f"CLI {subcmd_args} failed: rc={proc.returncode}, stderr={proc.stderr}"
