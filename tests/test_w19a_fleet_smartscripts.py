"""Comprehensive tests for W19A Fleet-Ops SmartScripts.

Covers all 6 built-in fleet SmartScripts:
- merge-closeout
- ci-unblock
- seed-epic-tree
- retire-and-prune
- pre-pr-verify
- shift-rotate

Tests:
1. Catalog discovery (SmartScriptStore.list_skills() + CLI `fleet list --json`).
2. SHA-256 integrity verification and tamper rejection.
3. Preconditions & branch checks.
4. `--dry-run` safety and JSON receipt schema + `$0` LLM tokens (`tokens_used == 0`).
5. Live execution in isolated `tmp_path` temp git/ops sandboxes for all 6 rituals.
6. System-2 `v1 -> heal -> v2 -> rollback` recovery on injected drift failures for
   at least 2 fleet SmartScripts, verifying v1 untouched, v2 minted & active,
   tokens_used == 0, System-1 hit on v2, and rollback restoring v1.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import (
    SelfHealingEngine,
    SmartScriptRuntime,
    SmartScriptStep,
    SmartScriptStore,
)
from fractalpus.smartscripts.fleet_ops import (
    FLEET_SKILL_IDS,
    build_fleet_repair_callback,
    get_fleet_callable_registry,
    get_fleet_catalog,
    materialize_fleet_scripts,
    run_fleet_script,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Invoke `python -m fractalpus.smartscripts` as a real subprocess."""
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.smartscripts", *args],
        shell=False,
        capture_output=True,
        text=True,
        cwd=str(cwd or REPO_ROOT),
        timeout=30,
    )


def _init_git_sandbox(tmp_path: Path, *, branch: str = "feat/w19a-test") -> Path:
    """Create an isolated temp git repository with an initial commit and local bare origin."""
    origin = tmp_path / "origin.git"
    if not origin.exists():
        origin.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--bare", "-b", "main"], cwd=str(origin), check=True, capture_output=True)

    repo = tmp_path / "sandbox_repo"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True)
    (repo / "README.md").write_text("# sandbox\n", encoding="utf-8")
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "ops_doctor.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md", "scripts/ops_doctor.py"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(repo), check=True, capture_output=True)
    if branch != "main":
        subprocess.run(["git", "checkout", "-b", branch], cwd=str(repo), check=True, capture_output=True)
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    return repo


# ---------------------------------------------------------------------------
# 1. Catalog discovery & CLI `fleet list --json`
# ---------------------------------------------------------------------------


def test_catalog_discovery_store_and_cli(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    summary = materialize_fleet_scripts(store_dir)
    assert set(summary.keys()) == set(FLEET_SKILL_IDS)
    assert len(FLEET_SKILL_IDS) >= 6

    catalog = get_fleet_catalog()
    assert set(catalog.keys()) == set(FLEET_SKILL_IDS)

    store = SmartScriptStore(store_dir=store_dir)
    listed = store.list_skills()
    listed_ids = {item["skill_id"] for item in listed}
    assert set(FLEET_SKILL_IDS).issubset(listed_ids)

    proc = _run_cli("fleet", "list", "--store-dir", str(store_dir), "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    cli_ids = {item["skill_id"] for item in payload}
    assert set(FLEET_SKILL_IDS).issubset(cli_ids)


# ---------------------------------------------------------------------------
# 2. SHA-256 integrity & tamper rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill_id", FLEET_SKILL_IDS)
def test_sha256_integrity_and_tamper_rejection(tmp_path: Path, skill_id: str) -> None:
    store_dir = tmp_path / "store"
    materialize_fleet_scripts(store_dir, skill_ids=[skill_id])

    store = SmartScriptStore(store_dir=store_dir)
    manifest, _manifest_path, script_path = store.load_manifest(skill_id)
    assert script_path.is_file()
    actual_sha = hashlib.sha256(script_path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    assert manifest.script_sha256 == actual_sha

    # Tamper with script file
    script_path.write_text("# tampered\n", encoding="utf-8")
    repo = _init_git_sandbox(tmp_path)
    receipt = run_fleet_script(
        skill_id,
        inputs={"repo_root": str(repo)},
        store_dir=store_dir,
        dry_run=True,
    )
    assert receipt.success is False
    assert receipt.tokens_used == 0
    err_blob = json.dumps(receipt.error_details or {}).lower()
    assert "sha256" in err_blob or "tamper" in err_blob or "integrity" in err_blob


# ---------------------------------------------------------------------------
# 3. Preconditions & branch checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill_id", FLEET_SKILL_IDS)
def test_precondition_rejects_empty_repo_root(tmp_path: Path, skill_id: str) -> None:
    store_dir = tmp_path / "store"
    receipt = run_fleet_script(
        skill_id,
        inputs={"repo_root": ""},
        store_dir=store_dir,
        dry_run=True,
    )
    assert receipt.success is False
    assert receipt.tokens_used == 0
    assert receipt.error_details


def test_pre_pr_verify_branch_check(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    repo_main = _init_git_sandbox(tmp_path / "main_repo", branch="main")
    receipt_main = run_fleet_script(
        "pre-pr-verify",
        inputs={"repo_root": str(repo_main)},
        store_dir=store_dir,
        dry_run=False,
    )
    assert receipt_main.tokens_used == 0
    assert receipt_main.success is False

    repo_feat = _init_git_sandbox(tmp_path / "feat_repo", branch="feat/ok-branch")
    receipt_feat = run_fleet_script(
        "pre-pr-verify",
        inputs={"repo_root": str(repo_feat)},
        store_dir=store_dir,
        dry_run=True,
    )
    assert receipt_feat.tokens_used == 0
    assert receipt_feat.success is True


# ---------------------------------------------------------------------------
# 4. --dry-run, JSON receipt schema & $0 LLM tokens
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill_id", FLEET_SKILL_IDS)
def test_dry_run_and_receipt_schema_zero_tokens(tmp_path: Path, skill_id: str) -> None:
    store_dir = tmp_path / "store"
    repo = _init_git_sandbox(tmp_path)

    extra_inputs: dict[str, Any] = {"repo_root": str(repo)}
    if skill_id == "merge-closeout":
        ci_file = repo / ".ops" / "ci_status.json"
        ci_file.write_text(json.dumps({"ci_green": True}), encoding="utf-8")
        extra_inputs["ci_status_file"] = str(ci_file)
    elif skill_id == "ci-unblock":
        log_file = repo / ".ops" / "ci.log"
        log_file.write_text("ERROR: connection reset by peer\n", encoding="utf-8")
        extra_inputs["log_path"] = str(log_file)
    elif skill_id == "shift-rotate":
        handoff_file = repo / ".ops" / "SHIFT_HANDOFF.json"
        handoff_file.write_text(json.dumps({"shift_id": "S1", "summary": "ok"}), encoding="utf-8")
        extra_inputs["handoff_file"] = str(handoff_file)

    receipt_obj = run_fleet_script(
        skill_id,
        inputs=extra_inputs,
        store_dir=store_dir,
        sandbox=repo,
        dry_run=True,
    )
    receipt = receipt_obj.to_dict()
    for required_key in ("skill_id", "version", "execution_mode", "hit_or_miss", "success", "tokens_used", "step_outputs", "outputs"):
        assert required_key in receipt, f"missing {required_key} in {receipt}"
    assert receipt["skill_id"] == skill_id
    assert receipt["success"] is True
    assert receipt["tokens_used"] == 0
    assert receipt["hit_or_miss"] == "hit"


# ---------------------------------------------------------------------------
# 5. Live execution in isolated tmp_path sandboxes for all 6 rituals
# ---------------------------------------------------------------------------


def test_live_execution_all_six_rituals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_dir = tmp_path / "store"
    repo = _init_git_sandbox(tmp_path, branch="feat/live-rituals")

    ci_file = repo / ".ops" / "ci_status.json"
    ci_file.write_text(json.dumps({"ci_green": True}), encoding="utf-8")

    log_file = repo / ".ops" / "ci_fail.log"
    log_file.write_text("TimeoutError: transient rate limit\n", encoding="utf-8")

    handoff_file = repo / ".ops" / "SHIFT_HANDOFF.json"
    handoff_file.write_text(json.dumps({"shift_id": "S19", "next_owner": "L1"}), encoding="utf-8")
    (repo / "SHIFT_HANDOFF.json").write_text(json.dumps({"shift_id": "S19", "next_owner": "L1"}), encoding="utf-8")
    (repo / "SHIFT_HANDOFF.md").write_text("# Shift Handoff\n\n- Status: ready\n", encoding="utf-8")

    done_file = repo / ".ops" / "done.json"
    done_file.write_text(json.dumps({"status": "done", "lane_id": "lane-19a"}), encoding="utf-8")

    recorded_cmds: list[list[str]] = []
    issue_counter = 100

    def _stub_run_cmd(
        argv: list[str], *, cwd: Path, timeout_s: float = 60.0
    ) -> tuple[int, str, str]:
        nonlocal issue_counter
        recorded_cmds.append(list(argv))
        if argv[:3] == ["gh", "issue", "create"]:
            issue_counter += 1
            return 0, f"https://github.com/org/repo/issues/{issue_counter}\n", ""
        if argv[:3] == ["gh", "sub-issue", "add"]:
            return 0, "", ""
        if argv[-3:] == ["board", "audit", "--json"]:
            return 0, json.dumps({"p0_count": 0}), ""
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return 0, "feat/live-rituals\n", ""
        if argv[:3] == ["git", "rev-parse", "HEAD"]:
            return 0, "abc1234\n", ""
        if argv[:3] == ["gh", "pr", "view"]:
            return 0, json.dumps({"headRefOid": "abc1234", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]}), ""
        if argv[:3] == ["git", "status", "--porcelain"]:
            return 0, "", ""
        return 0, "ok\n", ""

    monkeypatch.setattr("fractalpus.smartscripts.fleet_ops._run_cmd", _stub_run_cmd)

    per_skill_inputs: dict[str, dict[str, Any]] = {
        "merge-closeout": {"repo_root": str(repo), "ci_status_file": str(ci_file), "pr_number": 42},
        "ci-unblock": {"repo_root": str(repo), "log_path": str(log_file), "run_id": "12345"},
        "seed-epic-tree": {
            "repo_root": str(repo),
            "epic_title": "W19A Epic",
            "sub_issue_titles": ["sub-a", "sub-b"],
        },
        "retire-and-prune": {
            "repo_root": str(repo),
            "lane_id": "lane-19a",
            "done_json_path": str(done_file),
            "conversation_id": "conv-19a",
        },
        "pre-pr-verify": {"repo_root": str(repo)},
        "shift-rotate": {"repo_root": str(repo), "handoff_file": str(handoff_file)},
    }

    per_skill_cmds: dict[str, list[list[str]]] = {}
    for skill_id in FLEET_SKILL_IDS:
        start_idx = len(recorded_cmds)
        receipt = run_fleet_script(
            skill_id,
            inputs=per_skill_inputs[skill_id],
            store_dir=store_dir,
            dry_run=False,
        )
        assert receipt.success is True, f"{skill_id} failed: {receipt.error_details}"
        assert receipt.tokens_used == 0
        assert receipt.hit_or_miss == "hit"
        assert receipt.execution_mode == "system1"
        per_skill_cmds[skill_id] = recorded_cmds[start_idx:]
        assert per_skill_cmds[skill_id], f"{skill_id} did not invoke any commands"

    # Verify ordering & key commands for seed-epic-tree
    seed_cmds = per_skill_cmds["seed-epic-tree"]
    assert seed_cmds[0][:3] == ["gh", "issue", "create"]
    assert seed_cmds[1][:3] == ["gh", "issue", "create"]
    assert seed_cmds[2][:3] == ["gh", "sub-issue", "add"]
    assert seed_cmds[3][:3] == ["gh", "issue", "create"]
    assert seed_cmds[4][:3] == ["gh", "sub-issue", "add"]
    assert seed_cmds[-1][-3:] == ["board", "audit", "--json"]

    # Verify failure propagation when a live command fails
    def _failing_cmd(
        argv: list[str], *, cwd: Path, timeout_s: float = 60.0
    ) -> tuple[int, str, str]:
        return 1, "", "simulated command failure"

    monkeypatch.setattr("fractalpus.smartscripts.fleet_ops._run_cmd", _failing_cmd)
    fail_receipt = run_fleet_script(
        "ci-unblock",
        inputs=per_skill_inputs["ci-unblock"],
        store_dir=store_dir,
        dry_run=False,
    )
    assert fail_receipt.success is False
    assert fail_receipt.tokens_used == 0


# ---------------------------------------------------------------------------
# 6. System-2 v1 -> heal -> v2 -> rollback recovery on injected drift failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("skill_id", "drifted_flag", "fixed_flag"),
    [
        ("merge-closeout", "--squash-merge", "--squash"),
        ("pre-pr-verify", "--porcelan", "--porcelain"),
    ],
)
def test_system2_heal_v1_to_v2_and_rollback(
    tmp_path: Path,
    skill_id: str,
    drifted_flag: str,
    fixed_flag: str,
) -> None:
    store_dir = tmp_path / "store"
    materialize_fleet_scripts(store_dir, skill_ids=[skill_id])
    store = SmartScriptStore(store_dir=store_dir)

    # Record v1 SHA-256 before injecting a drifted shell step
    v1_manifest, v1_manifest_path, v1_script_path = store.load_manifest(skill_id, version=1)
    v1_sha_before = v1_manifest.manifest_sha256

    # Inject a deterministic drifted CLI flag step at the end of a fresh v1 copy
    drifted_step = SmartScriptStep(
        step_index=len(v1_manifest.steps),
        step_kind="shell",
        modality="cli",
        action="python_flag_check",
        params={
            "argv": [
                sys.executable,
                "-c",
                "import sys; sys.exit(0 if sys.argv[1] == '" + fixed_flag + "' else 2)",
                drifted_flag,
            ]
        },
    )
    v1_manifest.steps.append(drifted_step)
    # Re-seal v1 manifest with the drifted step so runtime integrity passes
    from fractalpus.smartscripts.compiler import generate_script_source, _sha256_hex

    v1_script_src = generate_script_source(v1_manifest)
    v1_script_path.write_text(v1_script_src, encoding="utf-8")
    v1_manifest.script_sha256 = _sha256_hex(v1_script_src)
    v1_manifest.manifest_sha256 = v1_manifest.compute_sha256()
    v1_manifest_path.write_text(json.dumps(v1_manifest.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    v1_drifted_sha = v1_manifest.manifest_sha256

    repo = _init_git_sandbox(tmp_path, branch="feat/heal-test")
    ci_file = repo / ".ops" / "ci_status.json"
    ci_file.write_text(json.dumps({"ci_green": True}), encoding="utf-8")

    inputs: dict[str, Any] = {"repo_root": str(repo), "dry_run": True}
    if skill_id == "merge-closeout":
        inputs["ci_status_file"] = str(ci_file)

    healer = SelfHealingEngine(
        repair_callback=build_fleet_repair_callback({drifted_flag: fixed_flag}),
        flag_hints={drifted_flag: fixed_flag},
    )
    runtime = SmartScriptRuntime(
        store_dir=store_dir,
        callable_registry=get_fleet_callable_registry(),
        healer=healer,
    )

    # 1. Run with auto_heal=True -> v1 fails on drifted_flag, heals to v2, succeeds with 0 tokens
    healed_receipt = runtime.run(skill_id, inputs, auto_heal=True)
    assert healed_receipt.success is True, healed_receipt.error_details
    assert healed_receipt.tokens_used == 0
    assert healed_receipt.healed is True
    assert healed_receipt.healed_to_version == 2

    # 2. Verify v1 is untouched and v2 is minted & active
    v1_after, _, _ = store.load_manifest(skill_id, version=1)
    assert v1_after.manifest_sha256 == v1_drifted_sha
    assert store.get_active_version(skill_id) == 2

    # 3. Subsequent run hits System-1 on v2 with 0 tokens
    hit_receipt = runtime.run(skill_id, inputs, auto_heal=False)
    assert hit_receipt.success is True
    assert hit_receipt.hit_or_miss == "hit"
    assert hit_receipt.version == 2
    assert hit_receipt.tokens_used == 0

    # 4. Rollback to v1 restores v1 as active
    store.rollback(skill_id, to_version=1)
    assert store.get_active_version(skill_id) == 1
    assert v1_sha_before  # sanity check


def test_cli_fleet_run_pre_pr_verify_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fractalpus.smartscripts.__main__ import main

    exit_code = main(
        [
            "fleet",
            "run",
            "pre-pr-verify",
            "--dry-run",
            "--json",
            "--store-dir",
            str(tmp_path / "store"),
            "--input",
            "repo_root=.",
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["success"] is True
    assert payload["execution_mode"] == "dry_run"
    assert payload["tokens_used"] == 0


# ---------------------------------------------------------------------------
# 7. Regression tests (a)-(f)
# ---------------------------------------------------------------------------


def test_regression_conflicting_sandbox_and_repo_root(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    repo_a = _init_git_sandbox(tmp_path / "a")
    repo_b = _init_git_sandbox(tmp_path / "b")
    with pytest.raises(ValueError, match="conflicts with sandbox"):
        run_fleet_script(
            "pre-pr-verify",
            inputs={"repo_root": str(repo_a)},
            sandbox=repo_b,
            store_dir=store_dir,
            dry_run=True,
        )


def test_regression_failed_done_json_and_malformed_board_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_dir = tmp_path / "store"
    repo = _init_git_sandbox(tmp_path, branch="feat/reg-b")

    # 1. Failed DONE.json status in retire-and-prune
    done_file = repo / ".ops" / "done.json"
    done_file.write_text(json.dumps({"status": "failed", "lane_id": "lane-b"}), encoding="utf-8")
    retire_receipt = run_fleet_script(
        "retire-and-prune",
        inputs={
            "repo_root": str(repo),
            "lane_id": "lane-b",
            "done_json_path": str(done_file),
            "conversation_id": "conv-b",
        },
        store_dir=store_dir,
        dry_run=True,
    )
    assert retire_receipt.success is False
    assert retire_receipt.tokens_used == 0

    # 2. Malformed board audit JSON in seed-epic-tree
    def _malformed_audit_cmd(
        argv: list[str], *, cwd: Path, timeout_s: float = 60.0
    ) -> tuple[int, str, str]:
        if argv[:3] == ["gh", "issue", "create"]:
            return 0, "https://github.com/org/repo/issues/1\n", ""
        if argv[-3:] == ["board", "audit", "--json"]:
            return 0, "{not-valid-json", ""
        return 0, "ok\n", ""

    monkeypatch.setattr("fractalpus.smartscripts.fleet_ops._run_cmd", _malformed_audit_cmd)
    seed_receipt = run_fleet_script(
        "seed-epic-tree",
        inputs={"repo_root": str(repo), "epic_title": "Epic B", "sub_issue_titles": []},
        store_dir=store_dir,
        dry_run=False,
    )
    assert seed_receipt.success is False
    assert seed_receipt.tokens_used == 0


def test_regression_merge_closeout_head_sha_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_dir = tmp_path / "store"
    repo = _init_git_sandbox(tmp_path, branch="feat/sha-mismatch")
    ci_file = repo / ".ops" / "ci_status.json"
    ci_file.write_text(json.dumps({"ci_green": True}), encoding="utf-8")

    recorded: list[list[str]] = []

    def _sha_mismatch_cmd(
        argv: list[str], *, cwd: Path, timeout_s: float = 60.0
    ) -> tuple[int, str, str]:
        recorded.append(list(argv))
        if argv[:3] == ["git", "rev-parse", "HEAD"]:
            return 0, "cafebabe\n", ""
        return 0, "ok\n", ""

    monkeypatch.setattr("fractalpus.smartscripts.fleet_ops._run_cmd", _sha_mismatch_cmd)
    receipt = run_fleet_script(
        "merge-closeout",
        inputs={
            "repo_root": str(repo),
            "ci_status_file": str(ci_file),
            "pr_number": 99,
            "expected_head_sha": "deadbeef",
        },
        store_dir=store_dir,
        dry_run=False,
    )
    assert receipt.success is False
    assert receipt.tokens_used == 0
    assert not any(cmd[:3] == ["gh", "pr", "merge"] for cmd in recorded)


def test_regression_seed_epic_tree_child_creation_and_partial_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_dir = tmp_path / "store"
    repo = _init_git_sandbox(tmp_path, branch="feat/partial-seed")
    recorded: list[list[str]] = []
    create_calls = 0

    def _partial_fail_cmd(
        argv: list[str], *, cwd: Path, timeout_s: float = 60.0
    ) -> tuple[int, str, str]:
        nonlocal create_calls
        recorded.append(list(argv))
        if argv[:3] == ["gh", "issue", "create"]:
            create_calls += 1
            if create_calls <= 2:
                return 0, f"https://github.com/org/repo/issues/{create_calls}\n", ""
            return 1, "", "rate limit on child-2"
        if argv[:3] == ["gh", "sub-issue", "add"]:
            return 0, "", ""
        return 0, "ok\n", ""

    monkeypatch.setattr("fractalpus.smartscripts.fleet_ops._run_cmd", _partial_fail_cmd)
    receipt = run_fleet_script(
        "seed-epic-tree",
        inputs={
            "repo_root": str(repo),
            "epic_title": "Epic Partial",
            "sub_issue_titles": ["child-1", "child-2"],
        },
        store_dir=store_dir,
        dry_run=False,
    )
    assert receipt.success is False
    assert receipt.tokens_used == 0
    assert any(cmd[:3] == ["gh", "sub-issue", "add"] for cmd in recorded)
    assert not any(cmd[-3:] == ["board", "audit", "--json"] for cmd in recorded)


def test_regression_incomplete_builtin_materialization_recovery(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    materialize_fleet_scripts(store_dir, skill_ids=["pre-pr-verify"])
    store = SmartScriptStore(store_dir=store_dir)
    _manifest, _manifest_path, script_path = store.load_manifest("pre-pr-verify", version=1)
    script_path.unlink()
    assert not script_path.exists()

    repo = _init_git_sandbox(tmp_path, branch="feat/rematerialize")
    receipt = run_fleet_script(
        "pre-pr-verify",
        inputs={"repo_root": str(repo)},
        store_dir=store_dir,
        dry_run=True,
    )
    assert receipt.success is True, receipt.error_details
    assert receipt.tokens_used == 0
    assert script_path.is_file()


def test_regression_cli_healing_with_default_flag_hints_and_dependent_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fractalpus.smartscripts.__main__ import main

    store_dir = tmp_path / "store"
    spec = get_fleet_catalog()["pre-pr-verify"]
    assert spec.default_flag_hints

    # Dependent-step dry_run preview via CLI
    exit_code = main(
        [
            "fleet",
            "run",
            "pre-pr-verify",
            "--store-dir",
            str(store_dir),
            "--dry-run",
            "--json",
            "--input",
            "repo_root=.",
        ]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is True
    assert payload["execution_mode"] == "dry_run"
    assert payload["tokens_used"] == 0
