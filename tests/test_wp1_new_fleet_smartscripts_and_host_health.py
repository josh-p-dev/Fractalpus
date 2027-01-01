"""WP-1 (#7279) tests: host-health cure, merge-closeout merge_commit_sha + concurrency,
and 7 new 3-Gear (S0+S1+S2) Fleet SmartScripts."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.smartscripts.fleet_ops import _fleet_merge_squash_and_pull
from fractalpus.smartscripts.ops_pack import (
    OPS_SMARTSCRIPT_IDS,
    RELEASE_LIVE_VERIFY_CHECKLIST,
    list_ops_pack_specs,
    run_ops_pack_skill,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

REPO_ROOT = Path(__file__).resolve().parent.parent
OPS_PACKS_DIR = REPO_ROOT / "smartscripts" / "packs" / "ops"
S2_MODEL = "deepseek/deepseek-v4.1-flash-1214:floor"

NEW_SEVEN_SMARTSCRIPTS: tuple[str, ...] = (
    "fleet-wave-dispatch",
    "sniper-pr-open",
    "overdrive-fresh-repo-check",
    "audit-bundle-verify",
    "blood-effect-precheck",
    "live-hooks-zero-python-check",
    "release-live-verify",
)


@pytest.mark.parametrize("skill_id", (*NEW_SEVEN_SMARTSCRIPTS, "host-health"))
def test_declarative_3gear_pack_metadata_and_registration(skill_id: str) -> None:
    """Each pack must be registered and declare explicit S0 + S1 (jev) + S2 (deepseek)."""
    assert skill_id in OPS_SMARTSCRIPT_IDS
    pack_path = OPS_PACKS_DIR / f"{skill_id}.smartscript.json"
    assert pack_path.is_file(), f"Missing pack JSON: {pack_path}"

    data = json.loads(pack_path.read_text(encoding="utf-8"))
    assert data.get("id") == skill_id
    triad = data.get("triad_meta") or {}
    assert triad.get("is_triad_meta_pack") is True
    assert triad.get("cascade_order") == ["S0", "S1", "S2"]
    assert triad.get("s1_model") == MODEL_SLUG_JEV_1_16_0
    assert triad.get("s2_model") == S2_MODEL

    tiers = [step.get("tier") for step in data.get("steps", [])]
    assert tiers == ["S0", "S1", "S2"]

    spec_ids = {str(spec.get("id") or "") for spec in list_ops_pack_specs()}
    assert skill_id in spec_ids


@pytest.mark.parametrize("skill_id", (*NEW_SEVEN_SMARTSCRIPTS, "host-health"))
def test_run_ops_pack_skill_3gear_dry_run_shape(skill_id: str, tmp_path: Path) -> None:
    """Running each 3-Gear SmartScript in dry-run returns S0/S1/S2 gear receipts."""
    res = run_ops_pack_skill(skill_id, repo_root=tmp_path, dry_run=True)
    assert res["skill_id"] == skill_id
    assert res["exit_code"] == 0
    assert res["s1_model"] == MODEL_SLUG_JEV_1_16_0
    assert res["s2_model"] == S2_MODEL
    assert set(res["gears"].keys()) == {"S0", "S1", "S2"}


def test_host_health_mocked_runner_and_s1_s2_escalation(tmp_path: Path) -> None:
    """host-health escalates cleanly to S1/S2 when S0 detects a git failure."""

    def _failing_runner(argv: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
        return 1, "", "fatal: not a git repository"

    def _mock_jev(**kwargs: object) -> dict[str, str]:
        return {"outcome": "escalate"}

    def _mock_s2(**kwargs: object) -> dict[str, str]:
        return {"action": "run_git_init"}

    res = run_ops_pack_skill(
        "host-health",
        repo_root=tmp_path,
        dry_run=True,
        runner=_failing_runner,
        jev_fn=_mock_jev,
        s2_fn=_mock_s2,
    )
    assert res["healthy"] is False
    assert res["gears"]["S1"]["jev_used"] is True
    assert res["gears"]["S1"]["outcome"] == "escalate"
    assert res["gears"]["S2"]["invoked"] is True
    assert res["gears"]["S2"]["result"] == {"action": "run_git_init"}


def test_live_hooks_zero_python_check_detects_violation(tmp_path: Path) -> None:
    """live-hooks-zero-python-check flags python invocations in hooks.json."""
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text('{"cmd": "python hooks/session_start.py"}', encoding="utf-8")
    res = run_ops_pack_skill("live-hooks-zero-python-check", repo_root=tmp_path, hooks_path=str(hooks_file))
    assert res["healthy"] is False
    assert res["gears"]["S0"]["python_hits"] >= 1


def test_release_live_verify_covers_six_point_checklist(tmp_path: Path) -> None:
    """release-live-verify must include all 6 items from @cos-1 S12's checklist."""
    expected_items = {
        "four_python_isolated_version_check",
        "five_target_native_sha256_and_nativew_size",
        "tilde_orphan_sweep",
        "hooks_json_zero_python_native_direct",
        "autopilot_hub_pid_ram_engine_check",
        "language_server_log_tail_check",
    }
    assert set(RELEASE_LIVE_VERIFY_CHECKLIST) == expected_items
    res = run_ops_pack_skill("release-live-verify", repo_root=tmp_path, dry_run=True)
    assert set(res["gears"]["S0"]["checklist"]) == expected_items


def test_merge_closeout_emits_merge_commit_sha_dry_run(tmp_path: Path) -> None:
    """_fleet_merge_squash_and_pull must emit merge_commit_sha alongside merged_sha."""
    res = _fleet_merge_squash_and_pull(repo_root=str(tmp_path), pr_number=123, dry_run=True)
    assert res["exit_code"] == 0
    assert res["merged_sha"] == "dry-run-sha"
    assert res["merge_commit_sha"] == "dry-run-sha"


def test_merge_closeout_concurrent_dry_run_no_post_commit_deopt(tmp_path: Path) -> None:
    """Two concurrent merge-closeout invocations must both succeed without POST_COMMIT_DEOPT."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(_fleet_merge_squash_and_pull, repo_root=str(tmp_path), pr_number=100 + idx, dry_run=True)
            for idx in range(2)
        ]
        results = [f.result(timeout=15) for f in futures]
    for idx, res in enumerate(results):
        assert res["exit_code"] == 0
        assert res["pr_number"] == 100 + idx
        assert res["merge_commit_sha"] == "dry-run-sha"
        assert "POST_COMMIT_DEOPT" not in json.dumps(res)
