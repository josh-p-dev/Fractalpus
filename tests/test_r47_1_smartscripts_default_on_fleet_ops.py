"""Behavioral tests for Fleet-Ops SmartScripts CLI parity, anti-cascade safety,
manifest freshness versioning, and unverified seed accounting.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import fleet_ops
from fractalpus.smartscripts.fleet_starter_pack import seed_default_smartscripts
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
    generate_script_source,
)
from fractalpus.smartscripts.ledger_bridge import summarize_capability_ledger
from fractalpus.smartscripts.runtime import SmartScriptRuntime


# ---------------------------------------------------------------------------
# Helpers: real temp git repo & parser builders
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr or proc.stdout}"
        )
    return proc


def _init_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("fleet ops test\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "chore: initial commit")
    return repo


def _head_sha(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _build_real_bus_parser() -> argparse.ArgumentParser:
    """Build the real argparse parser for `fractalpus bus retire` and `bus rebind`."""
    from fractalpus.bus import rebind as bus_rebind
    from fractalpus.bus import retire as bus_retire

    parser = argparse.ArgumentParser(prog="fractalpus bus", allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True)
    # Use a minimal namespace holder because register_*_commands only wires parser args
    # and attaches default handler references.
    bus_retire.register_retire_commands(sub, org_bus_mod=None)  # type: ignore[arg-type]
    bus_rebind.register_rebind_commands(sub, org_bus_mod=None)  # type: ignore[arg-type]
    return parser


def _build_real_board_parser() -> argparse.ArgumentParser:
    """Build the real argparse parser for `fractalpus board`."""
    repo_root = str(Path(__file__).resolve().parents[1])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from scripts import gh_board

    return gh_board._build_parser(prog="fractalpus board")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _make_boundary_runner(
    captured_argv: list[list[str]],
    *,
    head_sha: str = "a" * 40,
) -> Any:
    """Capture external gh/bus/board/git-pull boundary invocations without touching the network."""

    def _fake_subprocess_run(
        argv: list[str],
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        del kwargs
        cmd = [str(a) for a in argv]
        captured_argv.append(cmd)

        def _done(rc: int, stdout: str, stderr: str) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args=cmd, returncode=rc, stdout=stdout, stderr=stderr)

        # gh pr view ...
        if cmd[:3] == ["gh", "pr", "view"]:
            return _done(
                0,
                json.dumps(
                    {
                        "headRefOid": head_sha,
                        "statusCheckRollup": [
                            {
                                "name": "ci",
                                "status": "COMPLETED",
                                "conclusion": "SUCCESS",
                            }
                        ],
                    }
                ),
                "",
            )
        # gh pr merge ...
        if cmd[:3] == ["gh", "pr", "merge"]:
            return _done(0, "merged\n", "")
        # gh issue comment ...
        if cmd[:3] == ["gh", "issue", "comment"]:
            return _done(0, "commented\n", "")
        # gh issue create ...
        if cmd[:3] == ["gh", "issue", "create"]:
            idx = sum(1 for c in captured_argv if c[:3] == ["gh", "issue", "create"])
            return _done(0, f"https://github.com/org/repo/issues/{100 + idx}\n", "")
        # gh run view ...
        if cmd[:3] == ["gh", "run", "view"]:
            return _done(0, "Error: connection reset by peer (timed out)\n", "")
        # gh run rerun ...
        if cmd[:3] == ["gh", "run", "rerun"]:
            return _done(0, "rerun queued\n", "")
        # gh release view ...
        if cmd[:3] == ["gh", "release", "view"]:
            return _done(0, json.dumps({"tagName": "v6.5.0", "assets": [], "isDraft": False, "isPrerelease": False}), "")
        # git pull / checkout / rev-parse / status / worktree / diff
        if cmd[:4] == ["git", "rev-parse", "--abbrev-ref", "HEAD"]:
            return _done(0, "main\n", "")
        if cmd[:2] == ["git", "rev-parse"]:
            return _done(0, f"{head_sha}\n", "")
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return _done(0, "", "")
        if cmd[:2] == ["git", "checkout"]:
            return _done(0, "Switched to branch 'main'\n", "")
        if cmd[:2] == ["git", "pull"]:
            return _done(0, "Already up to date.\n", "")
        if cmd[:3] == ["git", "worktree", "remove"]:
            return _done(0, "", "")
        if cmd[:3] == ["git", "worktree", "list"]:
            return _done(0, f"worktree {head_sha}\nHEAD {head_sha}\nbranch refs/heads/main\n", "")
        if cmd[:3] == ["git", "worktree", "prune"]:
            return _done(0, "", "")
        if cmd[:2] == ["git", "diff"]:
            return _done(0, "", "")
        if len(cmd) >= 4 and cmd[:2] == ["git", "-C"]:
            git_sub = cmd[3:]
            if git_sub[:1] == ["show-ref"]:
                return _done(1, "", "")
            if git_sub[:2] in (["worktree", "add"], ["worktree", "lock"]):
                return _done(0, "", "")
            if git_sub[:2] == ["rev-parse", "--show-toplevel"]:
                return _done(0, f"{cmd[2]}\n", "")
            if git_sub[:2] == ["status", "--short"]:
                return _done(0, "", "")
        # python -m fractalpus board audit --json
        if cmd == [sys.executable, "-m", "fractalpus", "board", "audit", "--json"]:
            return _done(
                0,
                json.dumps(
                    {
                        "repo": "org/repo",
                        "summary": {
                            "by_severity": {"P0": 0, "P1": 0, "P2": 0},
                            "total_findings": 0,
                        },
                        "findings": [],
                    }
                ),
                "",
            )
        if cmd[:3] == [sys.executable, "-m", "fractalpus"] and tuple(cmd[3:5]) in {
            ("board", "link"), ("board", "list"), ("bus", "retire"), ("bus", "rebind"), ("bus", "tidy"),
            ("autopilot", "status"), ("cascade", "report"), ("smartscripts", "list"),
        }:
            return _done(0, "{}\n", "")
        if cmd[:3] == [sys.executable, "-m", "fractalpus"] and cmd[3] in {
            "reopen-radar", "--version", "doctor", "upgrade",
        }:
            return _done(0, "{}\n" if "--json" in cmd else "fractalpus 6.5.0\n", "")
        if cmd[:5] == [sys.executable, "-W", "error::RuntimeWarning", "-m", "fractalpus"]:
            return _done(0, "fractalpus 6.5.0\n", "")
        if cmd[:2] == [sys.executable, "-B"] and cmd[2] in {
            "scripts/oss_shield_check.py", "scripts/check_public_hygiene.py", "scripts/borax_stub_audit.py",
        }:
            return _done(0, "ok\n", "")
        if cmd[:4] == [sys.executable, "-I", "-B", "scripts/anti_theater_guard.py"]:
            return _done(0, "ok\n", "")
        if cmd[:4] == [sys.executable, "-B", "-m", "fractalpus.rsi.immutable_rails"]:
            return _done(0, "ok\n", "")
        raise AssertionError(f"Unexpected subprocess: {cmd!r}")

    return _fake_subprocess_run


# ---------------------------------------------------------------------------
# 1. Real argparse parity tests (bus retire, bus rebind, board link, board audit)
# ---------------------------------------------------------------------------


def _write_shift_card(repo: Path, cid: str, **fields: Any) -> Path:
    path = repo / ".ops" / "shifts" / f"{cid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"conversation_id": cid, **fields}), encoding="utf-8")
    return path


def test_bus_retire_and_rebind_emitted_argv_parse_with_real_org_bus_parsers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    sha = _head_sha(repo)
    bus_parser = _build_real_bus_parser()
    board_parser = _build_real_board_parser()

    captured: list[list[str]] = []
    monkeypatch.setattr(fleet_ops.subprocess, "run", _make_boundary_runner(captured, head_sha=sha))

    # DONE.json for retire-and-prune
    done_path = repo / "DONE.json"
    done_path.write_text(
        json.dumps({"status": "completed", "slot": "lane_a", "conversation_id": "cid-retire-1"}),
        encoding="utf-8",
    )
    # SHIFT_HANDOFF files for shift-rotate
    (repo / "SHIFT_HANDOFF.md").write_text("# handoff\n", encoding="utf-8")
    (repo / "SHIFT_HANDOFF.json").write_text(json.dumps({"shift": 2}), encoding="utf-8")

    # 1) merge-closeout
    res_merge = fleet_ops._fleet_merge_cleanup_and_retire(
        repo_root=str(repo),
        lane_id="cid-merge-1",
        sub_issues=[2373],
        merged_sha=sha,
        dry_run=False,
    )
    assert res_merge["exit_code"] == 0

    # 2) retire-and-prune
    res_retire = fleet_ops._fleet_retire_lane_and_prune(
        repo_root=str(repo),
        lane_id="cid-retire-1",
        dry_run=False,
    )
    assert res_retire["exit_code"] == 0

    # 3) shift-rotate
    _write_shift_card(repo, "cid-new-shift", active=True)
    res_shift = fleet_ops._fleet_shift_rebind_and_retire(
        repo_root=str(repo),
        old_shift_id="cid-old-shift",
        new_shift_id="cid-new-shift",
        dry_run=False,
    )
    assert res_shift["exit_code"] == 0

    # 4) seed-epic-tree (board link + board audit)
    res_seed = fleet_ops._fleet_seed_create_epic_tree(
        repo_root=str(repo),
        epic_title="Test Epic",
        sub_issue_titles=["Sub 1"],
        labels=["level:L2"],
        dry_run=False,
    )
    assert res_seed["exit_code"] == 0
    res_audit = fleet_ops._fleet_seed_audit_board(repo_root=str(repo), dry_run=False)
    assert res_audit["exit_code"] == 0
    assert res_audit["p0_count"] == 0

    retire_cmds = [c for c in captured if "bus" in c and "retire" in c]
    rebind_cmds = [c for c in captured if "bus" in c and "rebind" in c]
    link_cmds = [c for c in captured if "board" in c and "link" in c]
    audit_cmds = [c for c in captured if "board" in c and "audit" in c]

    assert len(retire_cmds) == 3
    for cmd in retire_cmds:
        idx = cmd.index("retire")
        tail = cmd[idx:]
        assert "--conversation-id" in tail
        assert "--archive" in tail
        assert "--no-recursive" in tail
        assert "--no-reap-orphans" in tail
        parsed = bus_parser.parse_args(tail)
        assert parsed.archive is True
        assert parsed.recursive is False
        assert parsed.reap_orphans is False
        assert parsed.conversation_id in {"cid-merge-1", "cid-retire-1", "cid-old-shift"}

    assert len(rebind_cmds) == 1
    rebind_tail = rebind_cmds[0][rebind_cmds[0].index("rebind") :]
    assert "--from-parent" in rebind_tail
    assert "--to-parent" in rebind_tail
    parsed_rebind = bus_parser.parse_args(rebind_tail)
    assert parsed_rebind.from_parent == "cid-old-shift"
    assert parsed_rebind.to_parent == "cid-new-shift"

    assert len(link_cmds) == 1
    link_tail = link_cmds[0][link_cmds[0].index("link") :]
    parsed_link = board_parser.parse_args(link_tail)
    assert parsed_link.epic == 101
    assert parsed_link.issue == 102

    assert len(audit_cmds) == 1
    audit_tail = audit_cmds[0][audit_cmds[0].index("audit") :]
    parsed_audit = board_parser.parse_args(audit_tail)
    assert parsed_audit.json is True


def test_dry_run_planned_actions_match_canonical_cli_flags(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")

    merge_dry = fleet_ops._fleet_merge_cleanup_and_retire(
        repo_root=str(repo),
        lane_id="cid-m",
        dry_run=True,
    )
    assert (
        "fractalpus bus retire --conversation-id cid-m --archive --no-recursive --no-reap-orphans"
        in merge_dry["planned_actions"]
    )

    retire_dry = fleet_ops._fleet_retire_lane_and_prune(
        repo_root=str(repo),
        lane_id="cid-r",
        dry_run=True,
    )
    assert (
        "fractalpus bus retire --conversation-id cid-r --archive --no-recursive --no-reap-orphans"
        in retire_dry["planned_actions"]
    )

    shift_dry = fleet_ops._fleet_shift_rebind_and_retire(
        repo_root=str(repo),
        old_shift_id="cid-old",
        new_shift_id="cid-new",
        dry_run=True,
    )
    assert (
        "fractalpus bus rebind --from-parent cid-old --to-parent cid-new"
        in shift_dry["planned_actions"]
    )
    assert (
        "fractalpus bus retire --conversation-id cid-old --archive --no-recursive --no-reap-orphans"
        in shift_dry["planned_actions"]
    )

    retire_spec = fleet_ops.get_fleet_spec("retire-and-prune")
    assert "recursively retire" not in retire_spec.description.lower()
    assert "--no-recursive" in retire_spec.description


@pytest.mark.parametrize("old,new", [("", "new"), ("old", " "), ("old", " old "), ("old", "../other")])
@pytest.mark.parametrize("dry_run", [False, True])
def test_shift_rejects_invalid_ids_before_rebind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str, dry_run: bool,
) -> None:
    _write_shift_card(tmp_path, "old", active=True)
    _write_shift_card(tmp_path, "new", active=True)
    monkeypatch.setattr(fleet_ops.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected bus mutation"))
    result = fleet_ops._fleet_shift_rebind_and_retire(
        repo_root=str(tmp_path), old_shift_id=old, new_shift_id=new, dry_run=dry_run,
    )
    assert result["exit_code"] != 0


@pytest.mark.parametrize("card", [
    None,
    "broken JSON",
    {"conversation_id": "unrelated", "active": True},
    {"conversation_id": "new", "active": False},
    {"conversation_id": "new", "active": True, "retired": True},
    {"conversation_id": "new", "active": True, "status": "archived"},
    {"conversation_id": "new", "status": "completed"},
])
def test_shift_requires_active_successor_before_rebind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, card: Any,
) -> None:
    if card is not None:
        path = _write_shift_card(tmp_path, "new")
        path.write_text(card if isinstance(card, str) else json.dumps(card), encoding="utf-8")
    monkeypatch.setattr(fleet_ops.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected bus mutation"))
    result = fleet_ops._fleet_shift_rebind_and_retire(
        repo_root=str(tmp_path), old_shift_id="old", new_shift_id="new",
    )
    assert result["exit_code"] != 0
    assert "successor" in result["error"]


def test_shift_rechecks_successor_after_rebind_before_retiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_shift_card(tmp_path, "new", status="active")
    commands = []

    def rebind(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(argv[4])
        _write_shift_card(Path(kwargs["cwd"]), "new", active=False)
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(fleet_ops.subprocess, "run", rebind)
    result = fleet_ops._fleet_shift_rebind_and_retire(
        repo_root=str(tmp_path), old_shift_id="old", new_shift_id="new",
    )
    assert commands == ["rebind"]
    assert result["exit_code"] != 0
    assert "successor" in result["error"]


@pytest.mark.parametrize("audit", [
    {"p0_count": -1},
    {"summary": {"by_severity": {"P0": -1}}},
    {"p0_count": 0, "summary": {"by_severity": {"P0": 9}}},
    {"p0_count": 0, "summary": {"by_severity": {"P0": False}}},
])
def test_board_audit_rejects_invalid_or_conflicting_counts(tmp_path: Path, audit: dict[str, Any]) -> None:
    path = tmp_path / "audit.json"
    path.write_text(json.dumps(audit), encoding="utf-8")
    result = fleet_ops._fleet_seed_audit_board(repo_root=str(tmp_path), audit_json_path=str(path))
    assert result["exit_code"] != 0
    assert result["error"]
    assert "p0_count" not in result


def test_seed_audit_board_supports_live_summary_schema_and_fails_closed(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")

    live_ok = repo / "audit_live_ok.json"
    live_ok.write_text(
        json.dumps({"summary": {"by_severity": {"P0": 0, "P1": 1}}}),
        encoding="utf-8",
    )
    res_ok = fleet_ops._fleet_seed_audit_board(repo_root=str(repo), audit_json_path=str(live_ok))
    assert res_ok["exit_code"] == 0
    assert res_ok["p0_count"] == 0

    live_p0 = repo / "audit_live_p0.json"
    live_p0.write_text(
        json.dumps({"summary": {"by_severity": {"P0": 2, "P1": 0}}}),
        encoding="utf-8",
    )
    res_p0 = fleet_ops._fleet_seed_audit_board(repo_root=str(repo), audit_json_path=str(live_p0))
    assert res_p0["exit_code"] == 1
    assert res_p0["p0_count"] == 2

    invalid = repo / "audit_invalid.json"
    invalid.write_text(json.dumps({"summary": {"by_severity": {"P0": True}}}), encoding="utf-8")
    res_bad = fleet_ops._fleet_seed_audit_board(repo_root=str(repo), audit_json_path=str(invalid))
    assert res_bad["exit_code"] == 1


# ---------------------------------------------------------------------------
# 2. End-to-end SmartScriptRuntime execution for ALL 6 Fleet SmartScripts
# ---------------------------------------------------------------------------


def test_all_six_fleet_smartscripts_execute_via_runtime_without_inventing_savings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    sha = _head_sha(repo)
    ops_dir = repo / ".ops"
    store_dir = ops_dir / "smartscripts"
    ledger_path = ops_dir / "capability_ledger.jsonl"

    ci_status = repo / "ci_status.json"
    ci_status_bytes = json.dumps({"ci_green": True}).encode("utf-8")
    ci_status.write_bytes(ci_status_bytes)
    ci_status_sha = hashlib.sha256(ci_status_bytes).hexdigest()

    ci_log = repo / "ci_failed.log"
    ci_log.write_text("Network timeout while fetching dependency\n", encoding="utf-8")

    audit_json = repo / "board_audit.json"
    audit_json.write_text(
        json.dumps({"summary": {"by_severity": {"P0": 0, "P1": 0}}}),
        encoding="utf-8",
    )

    done_json = repo / "DONE.json"
    done_json.write_text(
        json.dumps({"status": "completed", "slot": "lane_1", "conversation_id": "cid-1"}),
        encoding="utf-8",
    )

    (repo / "SHIFT_HANDOFF.md").write_text("# Shift Handoff\n", encoding="utf-8")
    _write_shift_card(repo, "cid-shift-2", level="L0", created_utc="2026-12-25T00:00:00Z")
    (repo / "SHIFT_HANDOFF.json").write_text(
        json.dumps({"shift": 2, "status": "ready"}),
        encoding="utf-8",
    )

    captured: list[list[str]] = []
    monkeypatch.setattr(fleet_ops.subprocess, "run", _make_boundary_runner(captured, head_sha=sha))

    runtime = SmartScriptRuntime(store_dir=store_dir, ledger_path=ledger_path)

    skill_inputs: dict[str, dict[str, Any]] = {
        "merge-closeout": {
            "repo_root": str(repo),
            "pr_number": 42,
            "base_branch": "main",
            "lane_id": "cid-merge-e2e",
            "sub_issues": [2373],
            "ci_status_file": str(ci_status),
            "expected_ci_status_sha256": ci_status_sha,
            "expected_head_sha": sha,
            "dry_run": False,
        },
        "ci-unblock": {
            "repo_root": str(repo),
            "run_id": "999",
            "log_path": str(ci_log),
            "dry_run": False,
        },
        "seed-epic-tree": {
            "repo_root": str(repo),
            "epic_title": "Epic E2E",
            "sub_issue_titles": ["Sub A"],
            "labels": ["level:L2"],
            "audit_json_path": str(audit_json),
            "dry_run": False,
        },
        "retire-and-prune": {
            "repo_root": str(repo),
            "lane_id": "cid-retire-e2e",
            "done_json_path": str(done_json),
            "dry_run": False,
        },
        "pre-pr-verify": {
            "repo_root": str(repo),
            "skip_pytest": True,
            "base_ref": "HEAD",
            "dry_run": False,
        },
        "shift-rotate": {
            "repo_root": str(repo),
            "old_shift_id": "cid-shift-1",
            "new_shift_id": "cid-shift-2",
            "handoff_md_path": str(repo / "SHIFT_HANDOFF.md"),
            "handoff_json_path": str(repo / "SHIFT_HANDOFF.json"),
            "dry_run": False,
        },
        "worktree-forge": {
            "repo_root": str(repo),
            "branch": "feat/wt-forge-e2e",
            "worktree_path": str(tmp_path / "wt-forge-e2e"),
            "base": "main",
            "reason": "e2e-lock",
            "dry_run": False,
        },
        "issue-and-link": {
            "repo_root": str(repo),
            "repo": "org/repo",
            "title": "Issue E2E",
            "body": "Body E2E",
            "labels": ["level:L3"],
            "parent_epic": "101",
            "dry_run": False,
        },
        "worktree-and-bus-hygiene": {
            "repo_root": str(repo),
            "dry_run": False,
        },
        "roadmap-replenish": {
            "repo_root": str(repo),
            "dry_run": False,
        },
        "live-dogfood-crucible": {
            "repo_root": str(repo),
            "dry_run": False,
        },
        "release-verify-upgrade": {
            "repo_root": str(repo),
            "dry_run": False,
        },
    }

    for skill_id in fleet_ops.FLEET_SKILL_IDS:
        receipt = runtime.run(skill_id, skill_inputs[skill_id])
        assert receipt.success is True, f"{skill_id} failed: {receipt.error_details}"
        assert receipt.tokens_used == 0
        assert receipt.baseline_tokens_saved == 0
        seed = json.loads((store_dir / skill_id / "v1.manifest.json").read_text(encoding="utf-8"))
        assert seed["seed_status"] == "seeded_unverified"
        assert seed["verified_run_count"] == 0
        assert seed.get("provenance") != "live_execution"

    summary = summarize_capability_ledger(repo)
    assert summary["savings"]["tokens_saved"] == 0
    assert summary["counts"]["effective"] >= len(fleet_ops.FLEET_SKILL_IDS)

    ledger_events = _read_jsonl(ledger_path)
    effective_caps = {
        str(ev.get("capability_id"))
        for ev in ledger_events
        if ev.get("state") == "effective"
    }
    assert set(fleet_ops.FLEET_SKILL_IDS).issubset(effective_caps)


# ---------------------------------------------------------------------------
# 3. Manifest freshness versioning, schema export, and savings baselines
# ---------------------------------------------------------------------------


def test_schema_version_export_and_unmeasured_seed_baselines() -> None:
    assert "FLEET_OPS_SCHEMA_VERSION" in fleet_ops.__all__
    assert isinstance(fleet_ops.FLEET_OPS_SCHEMA_VERSION, str)
    assert fleet_ops.FLEET_OPS_SCHEMA_VERSION.strip() != ""

    catalog = fleet_ops.get_fleet_catalog()
    assert set(fleet_ops.FLEET_SKILL_IDS).issubset(catalog.keys())
    for skill_id, spec in catalog.items():
        assert spec.steps, f"{skill_id} has no steps"
        for step in spec.steps:
            assert step.avg_tokens_used == 0
            assert step.avg_latency_ms == 0.0


def test_materialize_fleet_scripts_skill_id_compat_and_refresh_if_stale(tmp_path: Path) -> None:
    store_dir = tmp_path / "smartscripts"

    # Single skill_id kwarg compatibility (used by `fractalpus.smartscripts.__main__`)
    single = fleet_ops.materialize_fleet_scripts(store_dir, skill_id="merge-closeout")
    assert "merge-closeout" in single and len(single) == 1
    with pytest.raises(ValueError):
        fleet_ops.materialize_fleet_scripts(
            store_dir,
            skill_id="merge-closeout",
            skill_ids=["ci-unblock"],
        )

    # Full materialize
    fleet_ops.materialize_fleet_scripts(store_dir)

    # Up-to-date v1 is NOT rewritten when refresh_if_stale=True (mtime_ns unchanged)
    retire_dir = store_dir / "retire-and-prune"
    manifest_path = retire_dir / "v1.manifest.json"
    script_path = retire_dir / "v1_script.py"
    active_path = retire_dir / "active.json"
    before_m_mtime = manifest_path.stat().st_mtime_ns
    before_s_mtime = script_path.stat().st_mtime_ns
    time.sleep(0.02)

    fleet_ops.materialize_fleet_skill("retire-and-prune", store_dir, refresh_if_stale=True)
    assert manifest_path.stat().st_mtime_ns == before_m_mtime
    assert script_path.stat().st_mtime_ns == before_s_mtime

    # Write a legacy valid stale v1 manifest (authored estimates, valid sha256)
    stale_spec = fleet_ops.get_fleet_spec("ci-unblock")
    stale_steps = [
        SmartScriptStep(
            step_index=s.step_index,
            step_kind=s.step_kind,
            modality=s.modality,
            action=s.action,
            params=dict(s.params),
            avg_latency_ms=0.0,
            avg_tokens_used=1400,
        )
        for s in stale_spec.steps
    ]
    stale_manifest = SmartScriptManifest(
        skill_id="ci-unblock",
        workflow_name=stale_spec.workflow_name,
        version=1,
        schema_version="2.0",
        manifest_schema_version="2.0",
        input_schema=list(stale_spec.input_schema),
        preconditions=list(stale_spec.preconditions),
        steps=stale_steps,
        postconditions=list(stale_spec.postconditions),
        compiled_at_utc="2026-01-01T00:00:00Z",
        script_filename="v1_script.py",
    )
    stale_src = generate_script_source(stale_manifest)
    stale_manifest.script_sha256 = _sha256_hex(stale_src)
    stale_manifest.manifest_sha256 = stale_manifest.compute_sha256()
    ci_dir = store_dir / "ci-unblock"
    (ci_dir / "v1_script.py").write_text(stale_src, encoding="utf-8")
    stale_manifest.save(ci_dir / "v1.manifest.json")
    (ci_dir / "active.json").write_text(
        json.dumps({"skill_id": "ci-unblock", "active_version": 1}),
        encoding="utf-8",
    )

    # Default refresh_if_stale=False preserves existing valid v1 untouched
    kept_manifest, _, _ = fleet_ops.materialize_fleet_skill(
        "ci-unblock",
        store_dir,
        overwrite=False,
        refresh_if_stale=False,
    )
    assert kept_manifest.steps[0].avg_tokens_used == 1400

    # refresh_if_stale=True refreshes stale v1 to current built-in v1 with valid integrity
    refreshed_manifest, ref_m_path, ref_s_path = fleet_ops.materialize_fleet_skill(
        "ci-unblock",
        store_dir,
        overwrite=False,
        refresh_if_stale=True,
    )
    assert refreshed_manifest.schema_version == fleet_ops.FLEET_OPS_SCHEMA_VERSION
    assert all(s.avg_tokens_used == 0 for s in refreshed_manifest.steps)
    ok, reason = SmartScriptManifest.load(ref_m_path).verify_integrity(ref_s_path)
    assert (ok, reason) == (True, "ok")

    # Preserve custom user v2+ without downgrading
    custom_dir = store_dir / "shift-rotate"
    custom_spec = fleet_ops.get_fleet_spec("shift-rotate")
    v2_manifest = SmartScriptManifest(
        skill_id="shift-rotate",
        workflow_name="Custom Shift Rotate v2",
        version=2,
        parent_version=1,
        schema_version=fleet_ops.FLEET_OPS_SCHEMA_VERSION,
        manifest_schema_version=fleet_ops.FLEET_OPS_SCHEMA_VERSION,
        input_schema=list(custom_spec.input_schema),
        preconditions=list(custom_spec.preconditions),
        steps=list(custom_spec.steps),
        postconditions=list(custom_spec.postconditions),
        compiled_at_utc="2026-06-01T00:00:00Z",
        script_filename="v2_script.py",
    )
    v2_src = generate_script_source(v2_manifest)
    v2_manifest.script_sha256 = _sha256_hex(v2_src)
    v2_manifest.manifest_sha256 = v2_manifest.compute_sha256()
    (custom_dir / "v2_script.py").write_text(v2_src, encoding="utf-8")
    v2_manifest.save(custom_dir / "v2.manifest.json")
    (custom_dir / "active.json").write_text(
        json.dumps({"skill_id": "shift-rotate", "active_version": 2}),
        encoding="utf-8",
    )

    preserved, p_m_path, p_s_path = fleet_ops.materialize_fleet_skill(
        "shift-rotate",
        store_dir,
        overwrite=False,
        refresh_if_stale=True,
    )
    assert preserved.version == 2
    assert preserved.workflow_name == "Custom Shift Rotate v2"
    assert p_m_path.name == "v2.manifest.json"
    assert p_s_path.name == "v2_script.py"
    active_after = json.loads((custom_dir / "active.json").read_text(encoding="utf-8"))
    assert active_after["active_version"] == 2


@pytest.mark.parametrize("disabled", ["skill_disabled", "rollback_disabled"])
def test_stale_upgrade_preserves_operator_controls_and_rollback_history(
    tmp_path: Path, disabled: str,
) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    sid = "ci-unblock"
    manifest, path, script = fleet_ops.materialize_fleet_skill(sid, store)
    manifest.schema_version = manifest.manifest_schema_version = "2.0"
    manifest.enabled = disabled != "skill_disabled"
    manifest.rollback_disabled = disabled == "rollback_disabled"
    manifest.rollback_reason = "operator hold"
    manifest.consecutive_failures = 2
    source = generate_script_source(manifest)
    script.write_text(source, encoding="utf-8")
    manifest.script_sha256 = _sha256_hex(source)
    manifest.manifest_sha256 = manifest.compute_sha256()
    manifest.save(path)
    runtime = SmartScriptRuntime(store_dir=store)
    runtime.store.rollback(sid, 1, reason="operator hold")
    pointer = path.parent / "active.json"
    before = pointer.read_bytes()

    result = seed_default_smartscripts(tmp_path)
    assert sid not in result["all_seeded"]
    assert pointer.read_bytes() == before
    current = SmartScriptManifest.load(path)
    assert current.schema_version == fleet_ops.FLEET_OPS_SCHEMA_VERSION
    assert current.verify_integrity(script) == (True, "ok")
    assert current.rollback_reason == "operator hold" and current.consecutive_failures == 2
    assert not any(e["capability_id"] == sid for e in _read_jsonl(store.parent / "capability_ledger.jsonl"))
    receipt = runtime.run(sid, {"repo_root": str(tmp_path)})
    assert not receipt.success and receipt.fallback_reason == disabled


@pytest.mark.parametrize("problem", ["missing", "corrupt", "wrong_version", "missing_script"])
def test_upgrade_cannot_fall_back_to_v1_for_unresolved_custom_version(
    tmp_path: Path, problem: str,
) -> None:
    store = tmp_path / ".ops" / "smartscripts"
    sid = "merge-closeout"
    v1, path, _ = fleet_ops.materialize_fleet_skill(sid, store)
    directory = path.parent
    (directory / "active.json").write_text(
        json.dumps({"skill_id": sid, "active_version": 2}), encoding="utf-8"
    )
    custom, source = fleet_ops.build_fleet_manifest(sid, version=2)
    custom_path = directory / "v2.manifest.json"
    if problem == "corrupt":
        custom_path.write_text("{", encoding="utf-8")
    elif problem == "wrong_version":
        v1.save(custom_path)
    elif problem == "missing_script":
        custom.save(custom_path)
    if problem != "missing_script":
        (directory / "v2_script.py").write_text(source, encoding="utf-8")
    before = {p.name: p.read_bytes() for p in directory.iterdir()}
    with pytest.raises(ValueError, match="Cannot resolve active fleet skill"):
        seed_default_smartscripts(tmp_path)
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == before
    assert not (store.parent / "capability_ledger.jsonl").exists()
