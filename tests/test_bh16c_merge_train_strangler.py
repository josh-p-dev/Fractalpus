"""BH-16C (#9571): Strangler-Fig decomposition tests for merge_train_v2 -> merge_train_cells."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from fractalpus.autopilot import merge_train_cells, merge_train_v2
from fractalpus.autopilot.merge_batch_planner import PREligibilityResult

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_merge_train_v2_loc_reduced() -> None:
    v2_path = REPO_ROOT / "fractalpus" / "autopilot" / "merge_train_v2.py"
    cells_path = REPO_ROOT / "fractalpus" / "autopilot" / "merge_train_cells.py"
    assert cells_path.is_file()
    v2_lines = len(v2_path.read_text(encoding="utf-8").splitlines())
    cells_lines = len(cells_path.read_text(encoding="utf-8").splitlines())
    assert v2_lines < 2050, f"Expected merge_train_v2.py < 2050 LOC, got {v2_lines}"
    assert cells_lines >= 300, f"Expected merge_train_cells.py >= 300 LOC, got {cells_lines}"


def test_merge_train_cells_standalone_import_no_cycle() -> None:
    cells_path = REPO_ROOT / "fractalpus" / "autopilot" / "merge_train_cells.py"
    source = cells_path.read_text(encoding="utf-8")
    assert all(
        "import" not in line or "merge_train_v2" not in line
        for line in source.splitlines()
    ), "merge_train_cells.py must not import merge_train_v2"

    code = (
        "import fractalpus.autopilot.merge_train_cells as cells; "
        "assert hasattr(cells, 'NeverFreezeBranchCutRelease')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Standalone import failed: {proc.stderr}"


def test_public_api_parity_and_reexport_identity() -> None:
    shared_symbols = (
        "MergeVerifyStageResult",
        "MergeVerifyResult",
        "MergeCycleResult",
        "BranchCutReleaseResult",
        "NeverFreezeBranchCutRelease",
        "_load_jev_enabled_config",
        "_resolve_bon_mav_use_jev",
        "_annotate_bon_mav_jev_telemetry",
    )
    for name in shared_symbols:
        assert getattr(merge_train_v2, name) is getattr(merge_train_cells, name), f"{name} mismatch"

    assert hasattr(merge_train_v2, "MergeVerifyPipeline")
    assert hasattr(merge_train_v2, "MergeTrainDaemonV2")
    assert callable(merge_train_v2.triage_pr_with_hosted_jev)
    assert callable(merge_train_cells.triage_pr_with_hosted_jev)


def test_dataclasses_to_dict() -> None:
    stage = merge_train_cells.MergeVerifyStageResult(stage="ci", passed=True, outcome="ok")
    assert stage.to_dict()["stage"] == "ci"

    verify = merge_train_cells.MergeVerifyResult(
        approved=True,
        blocked_stage=None,
        reason="ok",
        escalation_reason="",
        stages={"ci": stage.to_dict()},
    )
    assert verify.to_dict()["approved"] is True

    cycle = merge_train_cells.MergeCycleResult(
        timestamp="2027-01-01T00:00:00+00:00",
        duration_ms=12.5,
        dry_run=True,
        scanned_count=3,
    )
    assert cycle.to_dict()["scanned_count"] == 3

    cut = merge_train_cells.BranchCutReleaseResult(
        timestamp="2027-01-01T00:00:00+00:00",
        version_tag="v1.2.3",
        bare_version="1.2.3",
        branch_name="release/v1.2.3",
        worktree_path="/tmp/wt",
        base_ref="origin/main",
        dry_run=True,
    )
    assert cut.to_dict()["version_tag"] == "v1.2.3"


def test_load_jev_enabled_and_resolve_bon_mav_use_jev(tmp_path: Path, monkeypatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(json.dumps({"jev": {"enabled": False}}), encoding="utf-8")

    monkeypatch.delenv("JEV_API_KEY", raising=False)
    assert merge_train_cells._load_jev_enabled_config(tmp_path) is False

    use_jev, info = merge_train_cells._resolve_bon_mav_use_jev(tmp_path, override=None)
    assert use_jev is False
    assert info["reason"] == "jev_config_disabled"

    use_jev_true, info_true = merge_train_cells._resolve_bon_mav_use_jev(tmp_path, override=True)
    assert use_jev_true is True
    assert info_true["reason"] == "explicit_true_missing_api_key"

    use_jev_false, info_false = merge_train_cells._resolve_bon_mav_use_jev(tmp_path, override=False)
    assert use_jev_false is False
    assert info_false["reason"] == "explicit_false_override"


def test_annotate_bon_mav_jev_telemetry() -> None:
    pr_ev = PREligibilityResult(
        pr_number=9571,
        eligible=True,
        reason="ok",
        head_sha="abc123def456",
        head_ref="sniper/bh16c",
    )
    report: dict = {"verdicts": [{"backend": "hosted_jev"}]}
    backend, receipt_id, telemetry = merge_train_cells._annotate_bon_mav_jev_telemetry(
        report,
        pr_ev=pr_ev,
        diff_text="diff --git a/x b/x",
        resolution={"override": None, "jev_enabled_config": True, "jev_api_key_present": True},
    )
    assert backend == "hosted_jev"
    assert receipt_id and receipt_id.startswith("jev-mt-")
    assert telemetry is None

    fb_report: dict = {"verdicts": []}
    fb_backend, fb_receipt_id, fb_telemetry = merge_train_cells._annotate_bon_mav_jev_telemetry(
        fb_report,
        pr_ev=pr_ev,
        diff_text="",
        resolution={"override": False, "jev_enabled_config": True, "jev_api_key_present": False},
    )
    assert fb_backend == "deterministic_explicit_off"
    assert fb_receipt_id is None
    assert fb_telemetry is not None and fb_telemetry["jev_fallback"] is False


def test_triage_pr_with_hosted_jev_forwarding_and_monkeypatch(monkeypatch) -> None:
    captured: dict = {}

    def _fake_triage(task_text: str, **kwargs):
        captured["task_text"] = task_text
        captured["kwargs"] = kwargs
        return SimpleNamespace(
            model_slug="jev-test-model",
            endpoint_url="https://example.invalid/jev",
            fail_closed=False,
            status="ok",
            fail_closed_reason=None,
            cost_provenance="hosted_test",
        )

    monkeypatch.setattr(merge_train_v2, "triage_with_hosted_jev", _fake_triage)
    out = merge_train_v2.triage_pr_with_hosted_jev(
        {"number": 9571, "title": "BH-16C strangler", "headRefName": "sniper/bh16c", "headRefOid": "deadbeef123456"}
    )
    assert out["pr_number"] == 9571
    assert out["model_slug"] == "jev-test-model"
    assert out["endpoint_url"] == "https://example.invalid/jev"
    assert out["status"] == "ok"
    assert "PR #9571" in captured["task_text"]


def test_never_freeze_branch_cut_release_dry_run(tmp_path: Path) -> None:
    def _runner(cmd: list[str], cwd: Path | None = None):
        return SimpleNamespace(returncode=0, stdout="origin/main\n", stderr="")

    cutter = merge_train_cells.NeverFreezeBranchCutRelease(
        repo_dir=tmp_path,
        audit_log_path=tmp_path / "audit.jsonl",
        runner=_runner,
    )
    res = cutter.execute("1.2.3", dry_run=True, push=True, open_backport_pr=True)
    assert res.version_tag == "v1.2.3"
    assert res.branch_name == "release/v1.2.3"
    assert res.dry_run is True
    assert any(s["step"] == "push_release" for s in res.steps)
    assert any(s["step"] == "backport_pr" for s in res.steps)
