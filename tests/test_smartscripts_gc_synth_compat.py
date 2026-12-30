"""Regression and behavior tests for Issue #4591 SmartScripts fixes:

1. Store GC noise cure (`store_gc.run_store_gc` & `is_noise_skill_id`):
   duplicate-token auto-JIT spam, shell/control-flow/exit-code fragments,
   strict protection of curated/active/pinned skills, dry-run vs delete.
2. Scan cluster synthesis & atomic 0-byte prevention (`script_hunter_cli`):
   UTF-16LE-BOM & UTF-8 scan JSONs, `smartscript.v2` DAG liftability,
   noise & forbidden/secret filtering, CLI error paths never creating 0-byte
   output files, and `hunt_candidates(..., output_path=...)` atomic writes.
3. Dynamic `fractalpus_version_compat` (`compiler` & `graduation`):
   semver constants, dynamic upper bound scaling across v5.x/v6.x,
   `reverify_skills()` passing `merge-closeout` with zero `SCHEMA_ABI_MISMATCH`,
   and explicit legacy compat preservation in `SmartScriptManifest.from_dict()`.
4. `worktree-and-bus-hygiene` starter SmartScript (`fleet_ops` & `fleet_starter_pack`):
   registered in `FLEET_SKILL_IDS`, seeded by `seed_default_smartscripts()`,
   emits `DEFAULT_FRACTALPUS_VERSION_COMPAT`, and executes cleanly with `dry_run=True`.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import (
    compiler,
    dag,
    fleet_ops,
    fleet_starter_pack,
    graduation,
    miner,
    script_hunter_cli,
    store_gc,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_skill_dir(
    store_dir: Path,
    skill_id: str,
    *,
    manifest_extra: dict[str, Any] | None = None,
    active_extra: dict[str, Any] | None = None,
    verified_run_count: int = 2,
    pinned: bool = False,
) -> Path:
    """Create a realistic v1 skill directory inside ``store_dir``."""
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    script_path = skill_dir / "v1_script.py"
    script_source = "def run(inputs):\n    return {'ok': True}\n"
    script_path.write_text(script_source, encoding="utf-8")
    script_sha256 = hashlib.sha256(script_source.encode("utf-8")).hexdigest()

    manifest: dict[str, Any] = {
        "skill_id": skill_id,
        "workflow_name": skill_id,
        "version": 1,
        "compiler_abi": "smartscripts.v2",
        "fractalpus_version_compat": compiler.DEFAULT_FRACTALPUS_VERSION_COMPAT,
        "compiled_at_utc": "2026-12-30T00:00:00Z",
        "script_path": str(script_path),
        "script_sha256": script_sha256,
        "verified_run_count": verified_run_count,
        "provenance": "live_execution" if skill_id.startswith("jit-") else "curated_fleet",
        "steps": [
            {
                "step_index": 0,
                "step_kind": "shell",
                "modality": "cli",
                "action": "run_command",
                "params": {"command": "git status --short"},
            }
        ],
    }
    if pinned:
        manifest["pinned"] = True
    if manifest_extra:
        manifest.update(manifest_extra)
    (skill_dir / "v1.manifest.json").write_text(
        json.dumps(manifest, indent=2),
        encoding="utf-8",
    )

    active: dict[str, Any] = {
        "skill_id": skill_id,
        "active_version": 1,
        "enabled": True,
    }
    if pinned:
        active["pinned"] = True
    if active_extra:
        active.update(active_extra)
    (skill_dir / "active.json").write_text(
        json.dumps(active, indent=2),
        encoding="utf-8",
    )
    return skill_dir


def _init_temp_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def _sample_scan_payload() -> dict[str, Any]:
    return {
        "scan_version": "s2",
        "clusters": [
            {
                "pattern_key": "pytest-and-ruff-verify",
                "frequency": 7,
                "harnesses": ["codex", "antigravity"],
                "reusable_upstream": True,
                "suggested_params": ["target_dir"],
                "sample_commands": [
                    "ruff check fractalpus/smartscripts",
                    "pytest -q tests/test_smartscripts_dag_and_gc.py",
                ],
            },
            {
                "pattern_key": "git-pr-preflight",
                "frequency": 4,
                "harnesses": ["antigravity"],
                "reusable_upstream": False,
                "suggested_params": ["branch"],
                "sample_commands": [
                    "git status --short",
                    "git diff --stat",
                    "Write-Output 'done'",
                ],
            },
            {
                "pattern_key": "pure-powershell-noise",
                "frequency": 12,
                "harnesses": ["antigravity"],
                "reusable_upstream": False,
                "suggested_params": [],
                "sample_commands": [
                    "Set-Location D:\\Fractalpus",
                    "Write-Host ok",
                    "$LASTEXITCODE",
                ],
            },
            {
                "pattern_key": "secret-leak-cluster",
                "frequency": 5,
                "harnesses": ["codex"],
                "reusable_upstream": True,
                "suggested_params": [],
                "sample_commands": [
                    "curl -H 'Authorization: Bearer "
                    + "sk-"
                    + "1234567890abcdefghijklmnop' https://example.com",
                ],
            },
            {
                "pattern_key": "below-min-freq",
                "frequency": 1,
                "harnesses": ["codex"],
                "reusable_upstream": True,
                "suggested_params": [],
                "sample_commands": ["git log -n 1"],
            },
        ],
    }


# ---------------------------------------------------------------------------
# Fix 1: Store GC noise cure
# ---------------------------------------------------------------------------


def test_store_gc_flags_and_removes_jit_spam_while_protecting_curated_and_pinned(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    store_dir.mkdir(parents=True)

    duplicate_spam = [
        "jit-git-git-17b87782",
        "jit-gh-gh-0420e9b4",
        "jit-fractalpus-fractalpus-a2ac54e2",
        "jit-pytest-pytest-rc-d88f8377",
    ]
    fragment_spam = [
        "jit-git-if-0aee1536",
        "jit-if-python-180cef42",
        "jit-if-write-output-17aa7e18",
        "jit-git-push-rc-4fe17920",
        "jit-ruff-r1-c1f4192a",
        "jit-ruff-rc-write-output-8a9cdbae",
        "jit-python-pt-94f50cce",
        "jit-pytest-py-ec-954d3faf",
    ]
    all_spam = duplicate_spam + fragment_spam

    protected_curated = [
        "ci-unblock",
        "merge-closeout",
        "retire-and-prune",
        "blood-check",
        "worktree-forge",
        "worktree-and-bus-hygiene",
        "stack-python-verify",
    ]
    pinned_jit = "jit-pinned-keep-1234abcd"
    all_protected = protected_curated + [pinned_jit]

    for sid in all_spam:
        _write_skill_dir(store_dir, sid, verified_run_count=2)
    for sid in protected_curated:
        _write_skill_dir(store_dir, sid, verified_run_count=0)
    _write_skill_dir(store_dir, pinned_jit, verified_run_count=2, pinned=True)

    # Dry-run: flags every spam dir, protects every curated/active/pinned dir, deletes nothing.
    dry = store_gc.run_store_gc(store_dir, dry_run=True)
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["errors"] == []

    flagged_ids = {entry["skill_id"] for entry in dry["noise_removed"]}
    assert set(all_spam).issubset(flagged_ids)
    assert flagged_ids.isdisjoint(all_protected)

    for sid in all_spam + all_protected:
        assert (store_dir / sid).is_dir(), f"dry_run must not delete {sid}"

    # Apply: removes spam dirs, keeps all curated/active/pinned dirs intact.
    applied = store_gc.run_store_gc(store_dir, dry_run=False)
    assert applied["ok"] is True
    assert applied["dry_run"] is False
    assert applied["errors"] == []

    removed_ids = {entry["skill_id"] for entry in applied["noise_removed"]}
    assert set(all_spam).issubset(removed_ids)
    assert removed_ids.isdisjoint(all_protected)

    for sid in all_spam:
        assert not (store_dir / sid).exists(), f"expected spam dir removed: {sid}"
    for sid in all_protected:
        assert (store_dir / sid).is_dir(), f"expected protected dir kept: {sid}"


# ---------------------------------------------------------------------------
# Fix 2: Scan cluster synthesis & atomic 0-byte prevention
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-8"])
def test_synthesize_from_scan_supports_utf16_bom_and_utf8_and_filters_noise(
    tmp_path: Path,
    encoding: str,
) -> None:
    payload = _sample_scan_payload()
    scan_path = tmp_path / f"hunt_scan_{encoding}.json"
    raw_text = json.dumps(payload, indent=2)
    if encoding == "utf-16-le":
        scan_path.write_bytes(b"\xff\xfe" + raw_text.encode("utf-16-le"))
    else:
        scan_path.write_text(raw_text, encoding="utf-8")

    out_path = tmp_path / f"hunt_synth_{encoding}.json"
    report = script_hunter_cli.synthesize_from_scan(scan_path, output_path=out_path)

    assert report["status"] == "ok"
    assert report["mode"] == "scan_synth"
    assert report["clusters_seen"] == 5
    assert report["candidate_count"] == 2
    assert report["noise_filtered"] >= 3
    assert report["rejected_forbidden"] == 1
    assert report["writes_performed"] == 1

    # Persisted output is non-empty valid JSON matching the report.
    assert out_path.is_file() and out_path.stat().st_size > 0
    persisted = json.loads(out_path.read_text(encoding="utf-8"))
    assert persisted["candidate_count"] == 2
    assert persisted["candidates"] == report["candidates"]

    pattern_keys = {c["pattern_key"] for c in report["candidates"]}
    assert pattern_keys == {"pytest-and-ruff-verify", "git-pr-preflight"}

    for cand in report["candidates"]:
        assert cand["schema_version"] == "smartscript.v2"
        assert cand["nodes"]
        assert not any("Write-Output" in step for step in cand["steps"])
        plan = dag.lift_plan(
            {
                "schema_version": "smartscript.v2",
                "plan_id": cand["skill_id"],
                "nodes": cand["nodes"],
            }
        )
        assert plan.canonical_hash()


def test_script_hunter_cli_scan_success_and_error_never_creates_zero_byte_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scan_path = tmp_path / "scan_bom.json"
    scan_path.write_bytes(b"\xff\xfe" + json.dumps(_sample_scan_payload()).encode("utf-16-le"))
    good_out = tmp_path / "synth_ok.json"

    rc = script_hunter_cli.main(
        ["--scan", str(scan_path), "--output", str(good_out), "--json"]
    )
    assert rc == 0
    stdout_json = json.loads(capsys.readouterr().out)
    assert stdout_json["status"] == "ok"
    assert stdout_json["candidate_count"] == 2
    assert good_out.is_file() and good_out.stat().st_size > 0

    # Missing scan file -> non-zero exit, NO output file created.
    missing_out = tmp_path / "should_not_exist_missing.json"
    rc_missing = script_hunter_cli.main(
        ["--scan", str(tmp_path / "does_not_exist.json"), "--output", str(missing_out), "--json"]
    )
    assert rc_missing != 0
    assert not missing_out.exists()
    err_missing = json.loads(capsys.readouterr().out)
    assert err_missing["status"] == "error"

    # Empty scan file -> non-zero exit, NO 0-byte output file created.
    empty_scan = tmp_path / "empty_scan.json"
    empty_scan.write_text("", encoding="utf-8")
    empty_out = tmp_path / "should_not_exist_empty.json"
    rc_empty = script_hunter_cli.main(
        ["--scan", str(empty_scan), "--output", str(empty_out), "--json"]
    )
    assert rc_empty != 0
    assert not empty_out.exists()
    err_empty = json.loads(capsys.readouterr().out)
    assert err_empty["status"] == "error"

    # Malformed scan JSON -> non-zero exit, NO 0-byte output file created.
    bad_scan = tmp_path / "bad_scan.json"
    bad_scan.write_text("{not valid json", encoding="utf-8")
    bad_out = tmp_path / "should_not_exist_bad.json"
    rc_bad = script_hunter_cli.main(
        ["--scan", str(bad_scan), "--output", str(bad_out), "--json"]
    )
    assert rc_bad != 0
    assert not bad_out.exists()
    err_bad = json.loads(capsys.readouterr().out)
    assert err_bad["status"] == "error"


def test_hunt_candidates_writes_non_empty_json_atomically(tmp_path: Path) -> None:
    trace_path = tmp_path / "cognitive_traces.jsonl"
    rows = [
        {"session_id": "s1", "command_skeleton": "ruff check fractalpus", "is_ok": True},
        {"session_id": "s1", "command_skeleton": "pytest -q tests/unit", "is_ok": True},
        {"session_id": "s2", "command_skeleton": "ruff check fractalpus", "is_ok": True},
        {"session_id": "s2", "command_skeleton": "pytest -q tests/unit", "is_ok": True},
    ]
    trace_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    out_path = tmp_path / "hunt_out.json"
    report = script_hunter_cli.hunt_candidates(
        trace_path=trace_path,
        min_occurrences=2,
        min_steps=2,
        max_steps=3,
        output_path=out_path,
    )

    assert report["status"] == "ok"
    assert report["writes_performed"] == 1
    assert report["candidates"]
    assert out_path.is_file() and out_path.stat().st_size > 0
    loaded = json.loads(out_path.read_text(encoding="utf-8"))
    assert loaded["candidates"] == report["candidates"]


# ---------------------------------------------------------------------------
# Fix 3: Dynamic fractalpus_version_compat
# ---------------------------------------------------------------------------


def test_version_compat_constants_scale_and_reverify_passes_v5_and_v6(
    tmp_path: Path,
) -> None:
    assert compiler.SEMVER_3_1_0 == "3.1.0"
    assert compiler.SEMVER_4_0_0 == "4.0.0"
    assert miner.FRACTALPUS_VERSION_COMPAT == compiler.DEFAULT_FRACTALPUS_VERSION_COMPAT

    assert graduation._version_satisfies("5.9.0", compiler.DEFAULT_FRACTALPUS_VERSION_COMPAT)
    assert graduation._version_satisfies("6.2.0", compiler.DEFAULT_FRACTALPUS_VERSION_COMPAT)

    compat_v6 = compiler.default_fractalpus_version_compat("6.2.0")
    assert graduation._version_satisfies("6.2.0", compat_v6)
    assert graduation._version_satisfies("7.0.0", compat_v6)
    assert not graduation._version_satisfies("8.0.0", compat_v6)

    # Reverify a real merge-closeout manifest on v5.9.0 and v6.2.0.
    manifest, _ = fleet_ops.build_fleet_manifest("merge-closeout")
    assert manifest.fractalpus_version_compat == compiler.DEFAULT_FRACTALPUS_VERSION_COMPAT

    store_dir = tmp_path / "store"
    store_dir.mkdir(parents=True)
    active_payload = {
        "skills": {
            "merge-closeout": {
                "compiler_abi": graduation.COMPILER_ABI_V2,
                "fractalpus_version_compat": manifest.fractalpus_version_compat,
                "active_version": 1,
                "enabled": True,
            }
        }
    }
    (store_dir / "active.json").write_text(json.dumps(active_payload, indent=2), encoding="utf-8")

    for ver in ("5.9.0", "6.2.0"):
        res = graduation.reverify_skills(store_dir, all_skills=True, current_version=ver)
        assert res["ok"] is True
        assert res["passed"] == ["merge-closeout"]
        assert res["failed"] == []


def test_manifest_from_dict_preserves_explicit_legacy_version_compat() -> None:
    manifest, _ = fleet_ops.build_fleet_manifest("merge-closeout")
    data = manifest.to_dict()
    legacy_compat = ">=3.0.0,<4.0.0"
    data["fractalpus_version_compat"] = legacy_compat

    loaded = compiler.SmartScriptManifest.from_dict(data)
    assert loaded.fractalpus_version_compat == legacy_compat


# ---------------------------------------------------------------------------
# Fix 4: worktree-and-bus-hygiene starter SmartScript
# ---------------------------------------------------------------------------


def test_worktree_and_bus_hygiene_seeded_and_executes_dry_run(tmp_path: Path) -> None:
    assert "worktree-and-bus-hygiene" in fleet_ops.FLEET_SKILL_IDS

    repo = tmp_path / "repo"
    _init_temp_git_repo(repo)
    store_dir = repo / ".ops" / "smartscripts"

    seed_result = fleet_starter_pack.seed_default_smartscripts(
        repo,
        store_dir=store_dir,
        include_stack_packs=False,
        record_ledger=False,
    )
    assert seed_result["ok"] is True
    assert "worktree-and-bus-hygiene" in seed_result["universal_seeded"]

    manifest_path = store_dir / "worktree-and-bus-hygiene" / "v1.manifest.json"
    assert manifest_path.is_file()
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest = compiler.SmartScriptManifest.from_dict(manifest_data)
    assert manifest.fractalpus_version_compat == compiler.DEFAULT_FRACTALPUS_VERSION_COMPAT
    assert graduation._version_satisfies("5.9.0", manifest.fractalpus_version_compat)
    assert graduation._version_satisfies("6.2.0", manifest.fractalpus_version_compat)

    receipt = fleet_ops.run_fleet_script(
        "worktree-and-bus-hygiene",
        {"repo_root": str(repo)},
        store_dir=store_dir,
        dry_run=True,
    )
    assert receipt.success is True, f"dry_run failed: {receipt.error_details}"
    assert receipt.outputs is not None
    assert receipt.error_details == {} or receipt.error_details is None


# ---------------------------------------------------------------------------
# Addendum #9: fleet.merge.squash_and_pull skip_local_pull safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("skip_local_pull", "porcelain", "branch", "expected_reason"),
    [
        (True, "", "main", "skip_local_pull_requested"),
        (False, " M fractalpus/smartscripts/fleet_ops.py\n", "main", "dirty_worktree"),
        (False, "", "feat/lane-branch", "non_main_branch:feat/lane-branch"),
    ],
)
def test_merge_squash_and_pull_skip_local_pull_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skip_local_pull: bool,
    porcelain: str,
    branch: str,
    expected_reason: str,
) -> None:
    repo = tmp_path / "repo"
    _init_temp_git_repo(repo)
    head_sha = "b" * 40
    calls: list[list[str]] = []

    def _fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        cmd = [str(a) for a in argv]
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps(
                    {
                        "state": "OPEN",
                        "headRefOid": head_sha,
                        "statusCheckRollup": [
                            {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}
                        ],
                    }
                ),
                stderr="",
            )
        if cmd[:3] == ["gh", "pr", "merge"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="merged\n", stderr="")
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=porcelain, stderr="")
        if cmd[:4] == ["git", "rev-parse", "--abbrev-ref", "HEAD"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=f"{branch}\n", stderr="")
        if cmd[:3] == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=f"{head_sha}\n", stderr="")
        if cmd[:2] in (["git", "checkout"], ["git", "pull"]):
            raise AssertionError(f"Must not run checkout/pull when skipped: {cmd!r}")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(fleet_ops.subprocess, "run", _fake_run)

    result = fleet_ops._fleet_merge_squash_and_pull(
        repo_root=str(repo),
        pr_number=4629,
        base_branch="main",
        expected_head_sha=head_sha,
        skip_local_pull=skip_local_pull,
        dry_run=False,
    )

    assert result["exit_code"] == 0, f"unexpected error: {result}"
    assert result["local_pull_skipped"] is True
    assert result["local_pull_skipped_reason"] == expected_reason
    assert not any(c[:2] in (["git", "checkout"], ["git", "pull"]) for c in calls)
