"""Real behavioral tests for FU-2: fractalpus eval init | run | harvest."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands.cli_cells import jev_ci_peer_cell
from fractalpus.eval import standalone_ergonomics as se
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", str(repo_dir)],
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8", newline="\n")
    subprocess.run(
        ["git", "-C", str(repo_dir), "add", "README.md"],
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "initial"],
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )


def _add_git_worktree(repo_dir: Path, wt_dir: Path, branch: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo_dir), "worktree", "add", "-b", branch, str(wt_dir)],
        check=True,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )


def test_bare_eval_exits_nonzero_with_subcommands(capsys: pytest.CaptureFixture[str]) -> None:
    rc_plain = cli_main(["eval"])
    captured_plain = capsys.readouterr()
    assert rc_plain != 0
    combined_plain = captured_plain.out + captured_plain.err
    for sub in ("init", "run", "harvest"):
        assert sub in combined_plain

    rc_json = cli_main(["eval", "--json"])
    captured_json = capsys.readouterr()
    assert rc_json != 0
    payload = json.loads(captured_json.out)
    assert payload["ok"] is False
    assert payload["subcommands"] == ["init", "run", "harvest"]


def test_init_clean_workspace_writes_eval_config_and_deterministic_attestation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = tmp_path / "clean_ws"
    ws.mkdir()
    (ws / "task.py").write_text("print('ok')\n", encoding="utf-8", newline="\n")

    rc = cli_main(["eval", "init", "--workspace", str(ws), "--heterogeneous", "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["preset"] == "heterogeneous"
    cfg_path = ws / "eval_config.json"
    assert cfg_path.is_file()

    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    att1 = saved["anti_contamination_attestation"]
    assert att1["clean"] is True
    assert len(att1["sha256"]) == 64

    # Re-run assertion directly to confirm deterministic SHA-256.
    att2 = se.assert_anti_contamination_paths(
        ws,
        docker_mounts=saved["docker_mounts"]["mounts"],
    )["anti_contamination_attestation"]
    assert att2 is not None
    assert att2["sha256"] == att1["sha256"]

    # Check all 6 tiers present in model_matrix and match config_loader.
    cl = se._load_config_loader()
    cfg = cl.load_config(cwd=ws)
    for tier in se.ORG_TIERS:
        assert saved["model_matrix"][tier] == cl.resolve_model(tier, cfg=cfg)


def test_same_model_pins_all_tiers_and_rejects_banned_and_mutual_exclusion(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = tmp_path / "model_ws"
    ws.mkdir()

    cl = se._load_config_loader()
    cfg = cl.load_config(cwd=ws)
    valid_model = cl.resolve_model("worker", cfg=cfg)

    rc_same = cli_main(
        ["eval", "init", "--workspace", str(ws), "--same-model", valid_model, "--json"]
    )
    payload_same = json.loads(capsys.readouterr().out)
    assert rc_same == 0
    assert payload_same["preset"] == "same_model"
    assert payload_same["same_model"] == valid_model
    assert set(se.ORG_TIERS).issubset(payload_same["model_matrix"])
    assert all(payload_same["model_matrix"][tier] == valid_model for tier in se.ORG_TIERS)

    # Dynamically derive a banned model string from config_loader policy.
    banned_subs = cl.resolve_banned_substrings(allow_l0=False, cfg=cfg)
    assert banned_subs
    banned_candidate = f"vendor-{banned_subs[0]}-test"
    rc_banned = cli_main(
        ["eval", "init", "--workspace", str(ws), "--same-model", banned_candidate, "--json"]
    )
    payload_banned = json.loads(capsys.readouterr().out)
    assert rc_banned != 0
    assert payload_banned["ok"] is False
    assert "banned" in payload_banned["error"].lower()

    # Mutual exclusion between --same-model and --heterogeneous.
    rc_mutex = cli_main(
        [
            "eval",
            "init",
            "--workspace",
            str(ws),
            "--same-model",
            valid_model,
            "--heterogeneous",
        ]
    )
    capsys.readouterr()
    assert rc_mutex != 0


def test_anti_contamination_rejects_overlap_pattern_and_docker_mount(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Workspace overlaps forbidden/held-out path (ancestor/descendant).
    held_root = tmp_path / "external_suite"
    ws_inside = held_root / "agent_ws"
    ws_inside.mkdir(parents=True)
    rc_overlap = cli_main(
        [
            "eval",
            "init",
            "--workspace",
            str(ws_inside),
            "--forbidden-path",
            str(held_root),
            "--json",
        ]
    )
    payload_overlap = json.loads(capsys.readouterr().out)
    assert rc_overlap != 0
    assert payload_overlap["ok"] is False
    assert any(v["kind"] == "workspace_forbidden_overlap" for v in payload_overlap["violations"])

    # 2. Built-in contamination pattern file inside workspace.
    ws_pat = tmp_path / "pattern_ws"
    ws_pat.mkdir()
    (ws_pat / "solution.patch").write_text("diff --git a/x b/x\n", encoding="utf-8", newline="\n")
    rc_pat = cli_main(["eval", "run", "--workspace", str(ws_pat), "--dry-run", "--json"])
    payload_pat = json.loads(capsys.readouterr().out)
    assert rc_pat != 0
    assert payload_pat["anti_contamination_clean"] is False
    assert any(v["kind"] == "workspace_contamination_pattern" for v in payload_pat["violations"])

    # 3. Docker bind mount overlaps forbidden/judge path.
    ws_clean = tmp_path / "clean_for_mount"
    ws_clean.mkdir()
    judge_dir = tmp_path / "private_data" / "judge_inputs"
    judge_dir.mkdir(parents=True)
    rc_mount = cli_main(
        [
            "eval",
            "run",
            "--workspace",
            str(ws_clean),
            "--ro-mount",
            f"{judge_dir}:/inputs/data",
            "--forbidden-path",
            str(judge_dir.parent),
            "--dry-run",
            "--json",
        ]
    )
    payload_mount = json.loads(capsys.readouterr().out)
    assert rc_mount != 0
    assert payload_mount["anti_contamination_clean"] is False
    kinds = {v["kind"] for v in payload_mount["violations"]}
    assert "docker_mount_source_forbidden_overlap" in kinds or "docker_mount_source_contamination_pattern" in kinds


def test_anti_contamination_rejects_symlink_into_held_out_dir(tmp_path: Path) -> None:
    ws = tmp_path / "sym_ws"
    ws.mkdir()
    secret_dir = tmp_path / "vault_data"
    secret_dir.mkdir()
    secret_file = secret_dir / "notes.txt"
    secret_file.write_text("hidden\n", encoding="utf-8", newline="\n")

    link_path = ws / "benign_name.txt"
    try:
        link_path.symlink_to(secret_file)
    except OSError as exc:
        pytest.skip(f"Symlink creation not permitted on this host: {exc}")

    report = se.assert_anti_contamination_paths(ws, forbidden_paths=[secret_dir])
    assert report["clean"] is False
    assert any(v["kind"] == "workspace_symlink_forbidden_overlap" for v in report["violations"])


def test_run_generates_isolated_docker_mounts_and_cleans_up_in_finally(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    ro_input = tmp_path / "inputs"
    ro_input.mkdir()
    (ro_input / "prompt.txt").write_text("task\n", encoding="utf-8", newline="\n")
    runs_dir = tmp_path / "runs"

    # Passing run with real temp git worktree + retire_hook.
    ws_pass = tmp_path / "ws_pass"
    ws_pass.mkdir()
    wt_pass = tmp_path / "wt_pass"
    _add_git_worktree(repo, wt_pass, "eval-pass-branch")
    retired_pass: list[str] = []

    pass_cmd = [
        sys.executable,
        "-c",
        "import json; print(json.dumps({'input_tokens': 120, 'output_tokens': 30, 'total_cost_usd': 0.015}))",
    ]
    rec_pass = se.run_eval(
        ws_pass,
        task_id="task-pass",
        runs_dir=runs_dir,
        ro_mounts=[f"{ro_input}:/inputs/ro"],
        network="none",
        command=pass_cmd,
        temp_worktrees=[wt_pass],
        sibling_cids=["cid-pass-1"],
        retire_hook=lambda cid: retired_pass.append(cid) or {"ok": True},
    )
    assert rec_pass["ok"] is True
    assert rec_pass["passed"] is True
    assert rec_pass["input_tokens"] == 120
    assert rec_pass["output_tokens"] == 30
    assert rec_pass["total_cost_usd"] == pytest.approx(0.015)
    assert not wt_pass.exists()
    assert retired_pass == ["cid-pass-1"]
    assert rec_pass["worktree_cleanup_receipts"][0]["ok"] is True
    assert rec_pass["retirement_receipts"][0]["ok"] is True
    docker_args = rec_pass["docker_mounts"]["docker_args"]
    assert "--network" in docker_args and "none" in docker_args
    assert any("readonly" in arg for arg in docker_args)

    # Failing run MUST still clean up worktree and retire sibling CID in finally.
    ws_fail = tmp_path / "ws_fail"
    ws_fail.mkdir()
    wt_fail = tmp_path / "wt_fail"
    _add_git_worktree(repo, wt_fail, "eval-fail-branch")
    retired_fail: list[str] = []

    fail_cmd = [sys.executable, "-c", "import sys; sys.exit(3)"]
    rec_fail = se.run_eval(
        ws_fail,
        task_id="task-fail",
        runs_dir=runs_dir,
        command=fail_cmd,
        temp_worktrees=[wt_fail],
        sibling_cids=["cid-fail-1"],
        retire_hook=lambda cid: retired_fail.append(cid) or {"ok": True},
    )
    assert rec_fail["ok"] is False
    assert rec_fail["passed"] is False
    assert rec_fail["exit_code"] == 3
    assert not wt_fail.exists()
    assert retired_fail == ["cid-fail-1"]
    assert rec_fail["worktree_cleanup_receipts"][0]["ok"] is True
    assert rec_fail["retirement_receipts"][0]["ok"] is True

    # Receipt JSON files were written to runs_dir.
    assert Path(rec_pass["receipt_path"]).is_file()
    assert Path(rec_fail["receipt_path"]).is_file()


def test_harvest_exports_unified_json_and_jsonl_telemetry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    cl = se._load_config_loader()
    cfg = cl.load_config(cwd=tmp_path)
    valid_model = cl.resolve_model("worker", cfg=cfg)

    receipts: list[dict[str, Any]] = [
        {
            "run_id": "r1",
            "task_id": "t1",
            "passed": True,
            "ok": True,
            "status": "passed",
            "exit_code": 0,
            "duration_ms": 100.0,
            "input_tokens": 100,
            "output_tokens": 50,
            "total_cost_usd": 0.01,
            "preset": "same_model",
            "same_model": valid_model,
            "model_matrix": {t: valid_model for t in se.ORG_TIERS},
            "anti_contamination_clean": True,
            "anti_contamination_attestation": {"sha256": "aaa"},
            "retirement_receipts": [{"conversation_id": "c1", "ok": True}],
            "worktree_cleanup_receipts": [{"path": "wt1", "ok": True}],
        },
        {
            "run_id": "r2",
            "task_id": "t2",
            "passed": True,
            "ok": True,
            "status": "passed",
            "exit_code": 0,
            "duration_ms": 200.0,
            "input_tokens": 200,
            "output_tokens": 100,
            "total_cost_usd": 0.02,
            "preset": "heterogeneous",
            "same_model": None,
            "model_matrix": {t: cl.resolve_model(t, cfg=cfg) for t in se.ORG_TIERS},
            "anti_contamination_clean": True,
            "anti_contamination_attestation": {"sha256": "bbb"},
            "retirement_receipts": [{"conversation_id": "c2", "ok": True}],
            "worktree_cleanup_receipts": [],
        },
        {
            "run_id": "r3",
            "task_id": "t3",
            "passed": False,
            "ok": False,
            "status": "failed",
            "exit_code": 1,
            "duration_ms": 300.0,
            "input_tokens": 300,
            "output_tokens": 150,
            "total_cost_usd": 0.03,
            "preset": "heterogeneous",
            "same_model": None,
            "model_matrix": {t: cl.resolve_model(t, cfg=cfg) for t in se.ORG_TIERS},
            "anti_contamination_clean": True,
            "anti_contamination_attestation": {"sha256": "ccc"},
            "retirement_receipts": [],
            "worktree_cleanup_receipts": [],
        },
    ]
    for r in receipts:
        (runs_dir / f"{r['run_id']}.json").write_text(
            json.dumps(r, indent=2) + "\n", encoding="utf-8", newline="\n"
        )

    out_json = tmp_path / "bundle.json"
    rc_json = cli_main(
        ["eval", "harvest", "--runs-dir", str(runs_dir), "--format", "json", "--out", str(out_json)]
    )
    capsys.readouterr()
    assert rc_json == 0
    bundle = json.loads(out_json.read_text(encoding="utf-8"))
    assert bundle["total_runs"] == 3
    assert bundle["passed"] == 2
    assert bundle["failed"] == 1
    assert bundle["pass_rate"] == pytest.approx(2 / 3, abs=1e-5)
    assert bundle["latency"]["total_duration_ms"] == pytest.approx(600.0)
    assert bundle["latency"]["mean_duration_ms"] == pytest.approx(200.0)
    assert bundle["latency"]["p50_duration_ms"] == pytest.approx(200.0)
    assert bundle["latency"]["p95_duration_ms"] == pytest.approx(290.0)
    assert bundle["cost"]["input_tokens"] == 600
    assert bundle["cost"]["output_tokens"] == 300
    assert bundle["cost"]["total_cost_usd"] == pytest.approx(0.06)
    assert bundle["models"]["same_model_runs"] == 1
    assert bundle["models"]["heterogeneous_runs"] == 2
    assert bundle["audit"]["all_anti_contamination_clean"] is True
    assert bundle["audit"]["all_retirements_clean"] is True
    assert bundle["audit"]["all_worktree_cleanups_clean"] is True

    # JSONL via passthrough_dispatch too.
    out_jsonl = tmp_path / "bundle.jsonl"
    rc_pt = jev_ci_peer_cell.passthrough_dispatch(
        ["eval", "harvest", "--runs-dir", str(runs_dir), "--format", "jsonl", "--out", str(out_jsonl)]
    )
    capsys.readouterr()
    assert rc_pt == 0
    lines = [json.loads(line) for line in out_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 4
    assert sum(1 for row in lines if row["record_type"] == "run") == 3
    summaries = [row for row in lines if row["record_type"] == "summary"]
    assert len(summaries) == 1
    assert summaries[0]["total_runs"] == 3
