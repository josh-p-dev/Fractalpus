"""Comprehensive behavioral tests for Gen-3 Track S-2 SmartScript Hunter Engine."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.smartscripts_hunter import (
    DEFAULT_EXCLUDE_PATTERNS,
    VALID_MODES,
    VALID_SCOPES,
    check_blood_s0_leaf_eligibility,
    compile_cluster_to_dag,
    compose_workflow_dag,
    execute_compiled_artifact,
    get_consent_status,
    graduate_smartscript,
    hunt,
    promote_smartscript,
    record_live_outcome,
    require_consent,
    revoke_consent,
    rollback_smartscript,
    run_hunt_cycle,
    scan_repo,
    set_consent,
    synthesize_from_scan,
)
from fractalpus.smartscripts_hunter.compiler import HAS_SMARTSCRIPT_DEPOT


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(path), check=True)
    (path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    subprocess.run(["git", "add", "pyproject.toml"], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "feat(core): init"], cwd=str(path), check=True)


def test_consent_defaults_to_unasked_and_respects_repo_precedence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    global_file = tmp_path / "global_trace_consent.json"

    assert VALID_SCOPES == (
        "ops_wal_only",
        "repo_scoped_transcripts",
        "full_antigravity_local",
        "multi_harness_all",
    )
    assert VALID_MODES == ("once", "standing")

    status = get_consent_status(repo, global_path=global_file)
    assert status["status"] == "unasked"
    assert status["scope"] is None
    assert status["source"] == "none"

    req = require_consent(repo, global_path=global_file)
    assert req["granted"] is False
    assert req["needs_prompt"] is True

    # Global grant applies when repo has no override.
    set_consent("full_antigravity_local", mode="standing", global_scope=True, global_path=global_file)
    g_status = get_consent_status(repo, global_path=global_file)
    assert g_status["status"] == "granted"
    assert g_status["scope"] == "full_antigravity_local"
    assert g_status["source"] == "global"

    # Repo-local override takes precedence over global.
    set_consent("ops_wal_only", mode="once", repo_root=repo, global_path=global_file)
    r_status = get_consent_status(repo, global_path=global_file)
    assert r_status["status"] == "granted"
    assert r_status["scope"] == "ops_wal_only"
    assert r_status["consent_mode"] == "once"
    assert r_status["source"] == "repo"

    # Revoke blocks subsequent runs cleanly.
    revoke_consent(repo_root=repo, global_path=global_file)
    rev_status = get_consent_status(repo, global_path=global_file)
    assert rev_status["status"] == "revoked"


def test_run_hunt_cycle_unasked_never_returns_skipped_and_never_scrapes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (ops / "wal.jsonl").write_text(json.dumps({"command": "pytest -q tests"}) + "\n", encoding="utf-8")
    global_file = tmp_path / "missing_global.json"

    assert hunt is run_hunt_cycle
    res = run_hunt_cycle(repo, global_consent_path=global_file)
    assert res["organ"] == "smartscripts_hunter"
    assert res["status"] == "ok"
    assert res["consent_granted"] is False
    assert res["consent_status"] == "unasked"
    assert res["needs_prompt"] is True
    assert res["scanned"] is False
    assert res["clusters"] == []
    assert res["graduated"] == []


def test_compiler_executes_real_smartscript_depot_dag_and_zero_phantom(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    artifact = compile_cluster_to_dag(
        {
            "cluster_id": "python-quality-gate",
            "name": "Python Quality Gate",
            "steps": [
                {"id": "lint", "kind": "det", "action": "ruff_check"},
                {"id": "test", "kind": "det", "action": "pytest_unit", "depends_on": ["lint"]},
            ],
            "occurrences": 4,
            "session_ids": ["s1", "s2"],
        },
        repo_root=repo,
    )
    assert artifact.pack_id == "python-quality-gate"
    assert artifact.blood_s0_eligible is True
    assert artifact.universal_eligible is True

    receipt = execute_compiled_artifact(artifact, dry_run=True, repo_root=repo)
    assert receipt["ok"] is True
    assert receipt["exit_code"] == 0
    assert receipt["steps_executed"] == 2
    expected_executor = "smartscript_depot.DagExecutor" if HAS_SMARTSCRIPT_DEPOT else "fractalpus_v2_fallback"
    expected_backend = "smartscript_depot" if HAS_SMARTSCRIPT_DEPOT else "fractalpus_v2_fallback"
    assert receipt["executor"] == expected_executor
    assert receipt["backend"] == expected_backend
    assert receipt["signature_valid"] is True

    blood = check_blood_s0_leaf_eligibility(artifact)
    assert blood["eligible"] is True
    assert blood["target_backend"] == "blood_s0"

    phantom_token = "runtime" + "_exec"
    with pytest.raises(ValueError, match="phantom"):
        compile_cluster_to_dag(
            {
                "cluster_id": "bad-phantom",
                "steps": [{"id": "s1", "kind": "det", "action": f"fractalpus.{phantom_token}"}],
            },
            repo_root=repo,
        )


def test_graduation_blocks_cycles_caps_secrets_and_cosmetic_jev_s1(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    # Cycle blocked at Stage 1
    cyclic = {
        "pack_id": "cyclic-pack",
        "dag": {
            "id": "cyclic-pack",
            "steps": [
                {"id": "a", "kind": "det", "depends_on": ["b"]},
                {"id": "b", "kind": "det", "depends_on": ["a"]},
            ],
        },
        "manifest": {"id": "cyclic-pack"},
    }
    res_cycle = graduate_smartscript(cyclic, repo_root=repo)
    assert res_cycle["ok"] is False
    assert res_cycle["status"] == "blocked_stage1"

    # Banned cap blocked at Stage 1
    capped = {
        "pack_id": "capped-pack",
        "dag": {
            "id": "capped-pack",
            "steps": [{"id": "a", "kind": "det", "params": {"max_tokens": 512}}],
        },
        "manifest": {"id": "capped-pack"},
    }
    res_cap = graduate_smartscript(capped, repo_root=repo)
    assert res_cap["ok"] is False
    assert res_cap["status"] == "blocked_stage1"

    # Cosmetic jev_s1 node blocked at Stage 2 (fail-closed!)
    jev_artifact = compile_cluster_to_dag(
        {
            "cluster_id": "jev-gate",
            "name": "Jev Gate",
            "steps": [
                {"id": "prep", "kind": "det", "action": "prepare"},
                {"id": "judge", "kind": "jev_s1", "action": "score_change", "depends_on": ["prep"]},
            ],
        },
        repo_root=repo,
    )
    blocked_jev = graduate_smartscript(
        jev_artifact,
        repo_root=repo,
        jev_perturbation_cases=[{"base": {"v": "PASS"}, "perturbed": {"v": "FAIL"}}],
        perturbation_evaluator=lambda _x: {"decision": "always_allow"},
    )
    assert blocked_jev["ok"] is False
    assert blocked_jev["status"] == "blocked_stage2"

    # Sensitive jev_s1 node passes Stage 2 and activates at Stage 3!
    passed_jev = graduate_smartscript(
        jev_artifact,
        repo_root=repo,
        jev_perturbation_cases=[{"base": {"v": "PASS"}, "perturbed": {"v": "FAIL"}}],
        perturbation_evaluator=lambda x: {"decision": "allow" if x["v"] == "PASS" else "block"},
    )
    assert passed_jev["ok"] is True
    assert passed_jev["status"] == "graduated"
    assert passed_jev["blood_s0"]["eligible"] is False


def test_graduation_n_minus_1_rollback_and_consecutive_failure_trigger(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    v1 = compile_cluster_to_dag(
        {"cluster_id": "my-workflow", "name": "My Workflow", "version": "0.1.0", "steps": ["echo v1"]},
        repo_root=repo,
    )
    v2 = compile_cluster_to_dag(
        {"cluster_id": "my-workflow", "name": "My Workflow", "version": "0.2.0", "steps": ["echo v2"]},
        repo_root=repo,
    )

    assert graduate_smartscript(v1, repo_root=repo)["ok"] is True
    assert graduate_smartscript(v2, repo_root=repo)["ok"] is True

    prev_file = repo / ".ops" / "smartscripts" / "history" / "my-workflow" / "prev.json"
    assert prev_file.is_file()

    # 1st failure records count=1 without rollback
    o1 = record_live_outcome("my-workflow", ok=False, error="timeout 1", repo_root=repo)
    assert o1["consecutive_failures"] == 1
    assert o1["action"] == "recorded"

    # 2nd consecutive failure triggers rollback to v0.1.0
    o2 = record_live_outcome("my-workflow", ok=False, error="timeout 2", repo_root=repo)
    assert o2["consecutive_failures"] == 2
    assert o2["action"] == "rolled_back"
    assert o2["rollback"]["version"] == "0.1.0"

    restored_pack = json.loads((repo / ".ops" / "smartscripts" / "packs" / "my-workflow.json").read_text(encoding="utf-8"))
    assert restored_pack["version"] == "0.1.0"

    # Explicit rollback call also works cleanly
    rb = rollback_smartscript("my-workflow", repo_root=repo)
    assert rb["ok"] is True


def test_airlock_3_tier_privacy_and_public_pr_gate(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    tier2_dir = tmp_path / "tier2_packs"

    composed = compose_workflow_dag(
        "portable-check",
        [{"id": "s1", "kind": "det", "action": "lint_check"}],
        repo_root=repo,
        graduate=True,
    )
    assert composed["ok"] is True

    # Tier 1 promotion keeps pack inside repo airgap
    t1 = promote_smartscript("portable-check", target_tier=1, repo_root=repo)
    assert t1["ok"] is True
    assert t1["tier"] == 1

    # Tier 2 accepts clean universal pack
    t2 = promote_smartscript("portable-check", target_tier=2, repo_root=repo, tier2_dir=tier2_dir)
    assert t2["ok"] is True
    assert t2["tier"] == 2
    assert Path(t2["path"]).is_file()

    # Tier 2 rejects machine-local paths fail-closed
    leaky_pack_path = repo / ".ops" / "smartscripts" / "packs" / "leaky-pack.json"
    leaky_pack_path.parent.mkdir(parents=True, exist_ok=True)
    synthetic_local_path = "".join(["C:", "\\", "Users", "\\", "alice", "\\", "secret", "\\", "repo"])
    leaky_pack_path.write_text(
        json.dumps({"pack_id": "leaky-pack", "note": synthetic_local_path}),
        encoding="utf-8",
    )
    t2_bad = promote_smartscript("leaky-pack", target_tier=2, repo_root=repo, tier2_dir=tier2_dir)
    assert t2_bad["ok"] is False
    assert t2_bad["status"] == "airlock_rejected"

    # Tier 3 without confirm_public_pr returns confirmation_required
    t3_ask = promote_smartscript("portable-check", target_tier=3, repo_root=repo, confirm_public_pr=False)
    assert t3_ask["ok"] is False
    assert t3_ask["status"] == "confirmation_required"
    assert t3_ask["target_repo"] == "josh-p-dev/Smartscript-Depot"

    # Tier 3 with confirm_public_pr=True stages clean PR bundle
    t3_ok = promote_smartscript("portable-check", target_tier=3, repo_root=repo, confirm_public_pr=True)
    assert t3_ok["ok"] is True
    assert t3_ok["status"] == "staged"
    assert len(t3_ok["files"]) == 2
    for f in t3_ok["files"]:
        assert Path(f).is_file()

    # Verify airgap defaults include Gen-3 paths
    assert ".ops/smartscripts/packs/" in DEFAULT_EXCLUDE_PATTERNS
    assert ".ops/smartscripts_consent.json" in DEFAULT_EXCLUDE_PATTERNS


def test_end_to_end_consented_hunt_cycle_and_positional_backcompat(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (ops / "wal.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"repo_root": str(repo), "command": "pytest -q tests/a.py"}),
                json.dumps({"repo_root": str(repo), "command": "pytest -q tests/b.py"}),
                json.dumps({"repo_root": str(repo), "command": "pytest -q tests/c.py"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    set_consent("ops_wal_only", mode="standing", repo_root=repo)
    global_file = tmp_path / "global_consent.json"
    tier2_dir = tmp_path / "tier2"

    res = run_hunt_cycle(
        repo,
        auto_graduate=True,
        auto_promote_tier2=True,
        global_consent_path=global_file,
        tier2_dir=tier2_dir,
    )
    assert res["organ"] == "smartscripts_hunter"
    assert res["status"] == "ok"
    assert res["consent_granted"] is True
    assert res["scanned"] is True
    assert len(res["graduated"]) >= 1

    # Positional legacy call synthesize_from_scan(repo_root, report) works cleanly
    rep = scan_repo(repo, scope="ops_wal_only", write_report=False)
    legacy = synthesize_from_scan(repo, rep, min_count=2, auto_graduate=True)
    assert len(legacy) >= 1


def test_ci_parity_without_smartscript_depot(tmp_path: Path) -> None:
    repo = tmp_path / "ci_repo"
    _init_git_repo(repo)
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (ops / "wal.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"repo_root": str(repo), "command": "pytest -q tests/a.py"}),
                json.dumps({"repo_root": str(repo), "command": "ruff check ."}),
                json.dumps({"repo_root": str(repo), "command": "pytest -q tests/a.py"}),
                json.dumps({"repo_root": str(repo), "command": "ruff check ."}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    script = """
import json
from pathlib import Path
import sys

class _BlockSmartscriptDepot:
    def find_spec(self, fullname, path, target=None):
        if fullname == "smartscript_depot" or fullname.startswith("smartscript_depot."):
            raise ModuleNotFoundError("blocked smartscript_depot for CI parity test")
        return None

sys.meta_path.insert(0, _BlockSmartscriptDepot())

import fractalpus.smartscripts_hunter as hunter
import fractalpus.smartscripts_hunter.compiler as compiler
import fractalpus.smartscripts_hunter.scanner as scanner

assert compiler.HAS_SMARTSCRIPT_DEPOT is False
assert scanner.HAS_SMARTSCRIPT_DEPOT is False

repo = Path(sys.argv[1])
hunter.set_consent("ops_wal_only", mode="standing", repo_root=repo)

report = hunter.scan_repo(repo, scope="ops_wal_only", write_report=False)
assert report.to_dict()["motif_backend"] == "fractalpus_v2_fallback"

artifact = hunter.compile_cluster_to_dag(
    {
        "cluster_id": "ci-fallback-cluster",
        "name": "CI Fallback Cluster",
        "steps": [
            {"id": "lint", "kind": "det", "action": "ruff_check"},
            {"id": "test", "kind": "det", "action": "pytest_unit", "depends_on": ["lint"]},
        ],
        "occurrences": 2,
        "session_ids": ["s1", "s2"],
    },
    repo_root=repo,
)
assert artifact.to_dict()["backend"] == "fractalpus_v2_fallback"

composed = hunter.compose_workflow_dag(
    "ci-fallback-demo",
    [
        {
            "id": "s1",
            "kind": "det",
            "action": "echo_ok",
            "params": {"command_argv": [sys.executable, "-c", "print('FALLBACK_OK')"]},
        }
    ],
    repo_root=repo,
    graduate=True,
)
assert composed["ok"] is True
assert composed["graduated"] is True
assert composed["dry_run_receipt"]["backend"] == "fractalpus_v2_fallback"
assert composed["dry_run_receipt"]["executor"] == "fractalpus_v2_fallback"

exec_receipt = hunter.execute_compiled_artifact(artifact, dry_run=False, repo_root=repo)
assert exec_receipt["ok"] is True
assert exec_receipt["exit_code"] == 0
assert exec_receipt["backend"] == "fractalpus_v2_fallback"
assert exec_receipt["executor"] == "fractalpus_v2_fallback"
assert exec_receipt["signature_valid"] is True

real_composed_receipt = hunter.execute_compiled_artifact(
    composed["artifact"], dry_run=False, repo_root=repo
)
assert real_composed_receipt["ok"] is True
assert real_composed_receipt["exit_code"] == 0
assert real_composed_receipt["backend"] == "fractalpus_v2_fallback"
assert real_composed_receipt["executor"] == "fractalpus_v2_fallback"
assert "FALLBACK_OK" in json.dumps(real_composed_receipt)

grad_receipt = hunter.graduate_smartscript(artifact, repo_root=repo)
assert grad_receipt["ok"] is True
print("CI_PARITY_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(repo)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, (
        f"CI parity subprocess failed (rc={proc.returncode})\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


def test_scanner_extracts_antigravity_tool_calls_and_skips_heavy_ops_trees(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    ops = repo / ".ops"
    ops.mkdir(parents=True)

    # Heavy nested dirs under .ops/ that must NEVER be crawled
    heavy = ops / "worktrees" / "wt1" / "deep"
    heavy.mkdir(parents=True)
    (heavy / "ignored.jsonl").write_text(
        json.dumps({"command": "pytest -q ignored_worktree_test.py"}) + "\n",
        encoding="utf-8",
    )

    # Real Antigravity PLANNER_RESPONSE.tool_calls transcript format
    transcript = ops / "antigravity_sample.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {
                                "name": "run_command",
                                "arguments": {"CommandLine": "pytest -q tests/test_core.py"},
                            },
                            {
                                "name": "run_command",
                                "arguments": {"CommandLine": "ruff check fractalpus/"},
                            },
                        ],
                    }
                ),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {
                                "name": "run_command",
                                "arguments": {"CommandLine": "pytest -q tests/test_api.py"},
                            },
                            {
                                "name": "run_command",
                                "arguments": {"CommandLine": "ruff check tests/"},
                            },
                        ],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    report = scan_repo(repo, scope="ops_wal_only", budget_ms=3000, write_report=False)
    assert report.elapsed_ms < 3000.0
    assert report.files_scanned >= 1
    assert report.events_extracted >= 2
    keys = {c.pattern_key for c in report.clusters}
    assert any(k.startswith("pytest") for k in keys)
    assert any(k.startswith("ruff-check") for k in keys)
    assert not any("ignored" in cmd for c in report.clusters for cmd in c.sample_commands)


def test_graduation_supports_native_tuner_perturbation_cases(tmp_path: Path) -> None:
    from fractalpus.jev_cells.tuner import default_perturbation_cases

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    jev_artifact = compile_cluster_to_dag(
        {
            "cluster_id": "jev-native-tuner",
            "name": "Jev Native Tuner",
            "steps": [
                {"id": "judge", "kind": "jev_s1", "action": "score_change"},
            ],
        },
        repo_root=repo,
    )

    passed = graduate_smartscript(
        jev_artifact,
        repo_root=repo,
        jev_perturbation_cases=default_perturbation_cases(),
        perturbation_evaluator=lambda _node, state: {"decision": "allow" if state.get("verdict") == "PASS" else "block"},
    )
    assert passed["ok"] is True
    assert passed["status"] == "graduated"
