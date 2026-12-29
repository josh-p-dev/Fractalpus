"""Behavioral tests for Gen-3 Track K multi-project L0 discovery, bootstrap, launch, transfer, and CLI."""

from __future__ import annotations

import argparse
import json
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands, get_command_spec, register_all_commands
from fractalpus.projects import (
    bootstrap_project,
    discover_projects,
    launch_project_l0,
    resolve_project_id_for_repo,
    transfer_swarm,
)


def _fake_cs_factory(conversations: list[dict[str, Any]]):
    calls: list[tuple[str, dict[str, Any]]] = []

    def _call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, dict(payload)))
        assert method == "ListConversations"
        return {"conversations": conversations}

    _call_cs.calls = calls  # type: ignore[attr-defined]
    return _call_cs


class _FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _build_cli_parser() -> argparse.ArgumentParser:
    discover_commands(reload=True)
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_all_commands(subparsers)
    return parser


# ---------------------------------------------------------------------------
# 1. discover_projects & resolve_project_id_for_repo
# ---------------------------------------------------------------------------


def test_discover_projects_groups_multiple_projects_and_normalizes_uris() -> None:
    convs = [
        {
            "conversationId": "cid-alpha-l0",
            "projectId": "proj-alpha",
            "workspaceUri": "file:///C:/repos/alpha",
            "annotations": {"pinned": True, "title": "[L0] Alpha Coordinator", "tags": ["l0"]},
            "state": "RUNNING",
        },
        {
            "conversationId": "cid-alpha-worker",
            "project_id": "proj-alpha",
            "workspaceRoot": "C:\\repos\\alpha",
            "annotations": {"pinned": False, "title": "Worker A", "tags": ["worker"]},
            "state": "IDLE",
        },
        {
            "conversationId": "cid-beta-l0",
            "projectId": "proj-beta",
            "workspaces": ["file:///opt/repos/beta"],
            "annotations": {"pinned": False, "title": "[L0] Beta Lead", "tags": ["level:l0"]},
            "state": "WAITING",
        },
        {
            "conversationId": "cid-beta-archived",
            "projectId": "proj-beta",
            "workspaces": ["file:///opt/repos/beta"],
            "annotations": {"pinned": True, "title": "[L0] Old Beta", "tags": ["archived"]},
            "state": "ARCHIVED",
        },
    ]
    call_cs = _fake_cs_factory(convs)
    res = discover_projects(call_cs=call_cs)

    assert res["ok"] is True
    assert res["total_conversations"] == 4
    by_id = {p["project_id"]: p for p in res["projects"]}
    assert set(by_id) == {"proj-alpha", "proj-beta"}

    alpha = by_id["proj-alpha"]
    assert alpha["conversation_count"] == 2
    assert any(w.lower().rstrip("/") == "c:/repos/alpha" for w in alpha["workspaces"])
    alpha_l0_ids = [s["conversation_id"] for s in alpha["active_l0_sessions"]]
    assert alpha_l0_ids == ["cid-alpha-l0"]

    beta = by_id["proj-beta"]
    assert beta["conversation_count"] == 2
    assert "/opt/repos/beta" in beta["workspaces"]
    beta_l0_ids = [s["conversation_id"] for s in beta["active_l0_sessions"]]
    assert beta_l0_ids == ["cid-beta-l0"]
    assert res["matched_project"] is None
    assert res["matched_project_id"] is None
    assert res["guidance"] == []


def test_discover_projects_matches_repo_and_handles_zero_conversations(tmp_path: Path) -> None:
    repo = tmp_path / "new-empty-repo"
    repo.mkdir()

    call_cs = _fake_cs_factory([])
    res = discover_projects(repo_path=repo, call_cs=call_cs)

    assert res["ok"] is True
    assert res["projects"] == []
    assert res["total_conversations"] == 0
    assert res["matched_project"] is None
    assert res["matched_project_id"] is None
    assert res["guidance"]
    joined = " ".join(res["guidance"]).lower()
    assert "--project-id" in joined
    assert "conversation" in joined

    assert resolve_project_id_for_repo(repo, call_cs=call_cs) is None


def test_resolve_project_id_for_repo_matches_tmp_path(tmp_path: Path) -> None:
    repo = tmp_path / "service-gamma"
    repo.mkdir()
    convs = [
        {
            "conversationId": "cid-gamma-1",
            "projectId": "proj-gamma",
            "workspaceRoot": str(repo),
            "annotations": {"pinned": True, "title": "[L0] Gamma"},
            "state": "RUNNING",
        }
    ]
    call_cs = _fake_cs_factory(convs)
    assert resolve_project_id_for_repo(repo, call_cs=call_cs) == "proj-gamma"


# ---------------------------------------------------------------------------
# 2. bootstrap_project
# ---------------------------------------------------------------------------


def test_bootstrap_project_idempotent_and_preserves_custom_keys(tmp_path: Path) -> None:
    repo = tmp_path / "repo-alpha"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    cfg_path = ops_dir / "fractalpus.json"
    cfg_path.write_text(
        json.dumps(
            {
                "custom_flag": True,
                "nested": {"keep": "me"},
                "gear_state": {"custom_gear_key": 42, "active_gear": "cruise"},
                "github": {"default_branch": "main", "repo": "acme/alpha"},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    first = bootstrap_project(repo, project_id="proj-alpha", gear="sprint")
    assert first["ok"] is True
    assert first["created"] is False
    assert first["antigravity_project_id"] == "proj-alpha"
    data1 = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data1["antigravity_project_id"] == "proj-alpha"
    assert data1["custom_flag"] is True
    assert data1["nested"] == {"keep": "me"}
    assert data1["gear_state"] == {"custom_gear_key": 42, "active_gear": "sprint"}
    assert data1["github"] == {"default_branch": "main", "repo": "acme/alpha"}

    # Re-run without optional overrides preserves everything.
    second = bootstrap_project(repo, project_id="proj-alpha")
    assert second["ok"] is True
    assert second["created"] is False
    data2 = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data2 == data1


def test_bootstrap_project_creates_new_config_from_discovery(tmp_path: Path) -> None:
    repo = tmp_path / "repo-discovered"
    repo.mkdir()
    call_cs = _fake_cs_factory(
        [
            {
                "conversationId": "cid-d1",
                "projectId": "proj-discovered",
                "workspaceRoot": str(repo),
            }
        ]
    )

    res = bootstrap_project(repo, github_repo="acme/discovered", call_cs=call_cs)
    assert res["ok"] is True
    assert res["created"] is True
    cfg_path = repo / ".ops" / "fractalpus.json"
    assert cfg_path.is_file()
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["antigravity_project_id"] == "proj-discovered"
    assert data["github"]["repo"] == "acme/discovered"
    assert isinstance(data["gear_state"], dict)


def test_bootstrap_project_fails_closed_missing_repo_or_undiscoverable(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    res_missing = bootstrap_project(missing, project_id="proj-x")
    assert res_missing["ok"] is False
    assert res_missing["error"] == "repo_path_not_found"

    repo = tmp_path / "unregistered"
    repo.mkdir()
    res_undisc = bootstrap_project(repo, call_cs=_fake_cs_factory([]))
    assert res_undisc["ok"] is False
    assert res_undisc["error"] == "project_id_not_discovered"
    assert not (repo / ".ops" / "fractalpus.json").exists()
    assert res_undisc.get("guidance")


# ---------------------------------------------------------------------------
# 3. launch_project_l0
# ---------------------------------------------------------------------------


def test_launch_project_l0_validates_inputs_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    brief = tmp_path / "brief.md"
    brief.write_text("# Brief\n", encoding="utf-8")

    r_pid = launch_project_l0("   ", repo, brief)
    assert r_pid["ok"] is False
    assert r_pid["error"] == "invalid_project_id"

    r_repo = launch_project_l0("proj-a", tmp_path / "missing-repo", brief)
    assert r_repo["ok"] is False
    assert r_repo["error"] == "repo_path_not_found"

    r_brief = launch_project_l0("proj-a", repo, tmp_path / "missing-brief.md")
    assert r_brief["ok"] is False
    assert r_brief["error"] == "brief_file_not_found"


def test_launch_project_l0_builds_exact_command_and_parses_receipt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    brief = tmp_path / "brief.md"
    brief.write_text("# Launch L0\n", encoding="utf-8")

    captured: list[list[str]] = []

    def _fake_runner(cmd: list[str], **kwargs: Any) -> _FakeCompleted:
        captured.append(list(cmd))
        return _FakeCompleted(
            returncode=0,
            stdout=json.dumps({"ok": True, "conversation_id": "cid-new-l0-99"}),
        )

    res = launch_project_l0(
        "proj-target",
        repo,
        brief,
        slot="l0-main",
        title="[L0] Target",
        epic=10,
        issue=42,
        model="gemini-4-neon-xhigh",
        runner=_fake_runner,
    )
    assert res["ok"] is True
    assert res["dry_run"] is False
    assert res["conversation_id"] == "cid-new-l0-99"
    assert len(captured) == 1
    cmd = captured[0]
    assert cmd[1:5] == ["-m", "fractalpus", "bus", "launch-one"]
    assert cmd[cmd.index("--level") + 1] == "L0"
    assert cmd[cmd.index("--project-id") + 1] == "proj-target"
    assert Path(cmd[cmd.index("--repo-root") + 1]) == repo.resolve()
    assert Path(cmd[cmd.index("--brief-file") + 1]) == brief.resolve()
    assert cmd[cmd.index("--slot") + 1] == "l0-main"
    assert cmd[cmd.index("--title") + 1] == "[L0] Target"
    assert cmd[cmd.index("--epic") + 1] == "10"
    assert cmd[cmd.index("--issue") + 1] == "42"
    assert cmd[cmd.index("--model") + 1] == "gemini-4-neon-xhigh"


def test_launch_project_l0_dry_run_skips_runner(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    brief = tmp_path / "brief.md"
    brief.write_text("# Dry Run\n", encoding="utf-8")

    called = False

    def _boom_runner(cmd: list[str], **kwargs: Any) -> _FakeCompleted:
        nonlocal called
        called = True
        raise AssertionError("runner must not be called during dry_run")

    res = launch_project_l0("proj-dry", repo, brief, dry_run=True, runner=_boom_runner)
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["conversation_id"] is None
    assert called is False
    assert "--project-id" in res["command"]
    assert "proj-dry" in res["command"]


# ---------------------------------------------------------------------------
# 4. transfer_swarm
# ---------------------------------------------------------------------------


def test_transfer_swarm_writes_handoff_and_inbox_without_cross_project_send(tmp_path: Path) -> None:
    target_repo = tmp_path / "target-repo"
    target_repo.mkdir()

    launch_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _fake_launcher(*args: Any, **kwargs: Any) -> dict[str, Any]:
        launch_calls.append((args, dict(kwargs)))
        return {"ok": True, "conversation_id": "cid-target-l0", "dry_run": kwargs.get("dry_run", False)}

    fences = ["fractalpus/projects/*.py", "tests/test_gen3_trackK_projects.py"]
    children = [{"conversation_id": "cid-child-1", "owns": ["src/a.py"]}]

    res = transfer_swarm(
        "cid-src-l0",
        "proj-target",
        target_repo,
        disjoint_file_fences=fences,
        source_children=children,
        summary="Handing off Track K ownership.",
        slot="l0-target",
        title="[L0] Target Transfer",
        launcher=_fake_launcher,
    )

    assert res["ok"] is True
    assert res["cross_project_send_message_used"] is False
    assert res["drain_policy"] == "source_children_drain_in_place"
    assert res["disjoint_file_fences"] == fences
    assert res["launch_receipt"]["conversation_id"] == "cid-target-l0"

    handoff_md = Path(res["handoff_md_path"])
    inbox_json = Path(res["inbox_message_path"])
    assert handoff_md.is_file()
    assert inbox_json.is_file()
    assert handoff_md == target_repo.resolve() / ".ops" / "TRANSFER_HANDOFF.md"
    assert inbox_json.parent == target_repo.resolve() / ".ops" / "cross_project_inbox"

    md_text = handoff_md.read_text(encoding="utf-8")
    assert "cid-src-l0" in md_text
    assert "proj-target" in md_text
    assert "source_children_drain_in_place" in md_text
    for fence in fences:
        assert fence in md_text

    inbox_data = json.loads(inbox_json.read_text(encoding="utf-8"))
    assert inbox_data["schema_version"] == "CrossProjectTransferV1"
    assert inbox_data["transfer_id"] == res["transfer_id"]
    assert inbox_data["from_l0_cid"] == "cid-src-l0"
    assert inbox_data["to_project_id"] == "proj-target"
    assert inbox_data["disjoint_file_fences"] == fences
    assert inbox_data["source_children"] == children
    assert inbox_data["drain_policy"] == "source_children_drain_in_place"

    assert len(launch_calls) == 1


# ---------------------------------------------------------------------------
# 5. CLI end-to-end via cellular command registry
# ---------------------------------------------------------------------------


def test_projects_cli_end_to_end_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = _build_cli_parser()
    assert get_command_spec("projects") is not None

    repo = tmp_path / "cli-repo"
    repo.mkdir()
    brief = tmp_path / "cli-brief.md"
    brief.write_text("# CLI Launch\n", encoding="utf-8")

    fake_org_bus = types.SimpleNamespace(
        call_cs=_fake_cs_factory(
            [
                {
                    "conversationId": "cid-cli-1",
                    "projectId": "proj-cli",
                    "workspaceRoot": str(repo),
                    "annotations": {"pinned": True, "title": "[L0] CLI Repo"},
                    "state": "RUNNING",
                }
            ]
        )
    )
    monkeypatch.setattr("fractalpus._paths.load_plugin_script", lambda name: fake_org_bus)

    # 1. discover --repo ... --json
    args_disc = parser.parse_args(["projects", "discover", "--repo", str(repo), "--json"])
    rc_disc = args_disc.func(args_disc)
    out_disc = json.loads(capsys.readouterr().out)
    assert rc_disc == 0
    assert out_disc["ok"] is True
    assert out_disc["matched_project_id"] == "proj-cli"

    # 2. bootstrap --repo ... --gear cruise --github-repo acme/cli --json
    args_boot = parser.parse_args(
        ["projects", "bootstrap", "--repo", str(repo), "--gear", "cruise", "--github-repo", "acme/cli", "--json"]
    )
    rc_boot = args_boot.func(args_boot)
    out_boot = json.loads(capsys.readouterr().out)
    assert rc_boot == 0
    assert out_boot["ok"] is True
    assert out_boot["antigravity_project_id"] == "proj-cli"

    # 3. launch --dry-run --json
    args_launch = parser.parse_args(
        [
            "projects",
            "launch",
            "--project-id",
            "proj-cli",
            "--repo",
            str(repo),
            "--brief-file",
            str(brief),
            "--dry-run",
            "--json",
        ]
    )
    rc_launch = args_launch.func(args_launch)
    out_launch = json.loads(capsys.readouterr().out)
    assert rc_launch == 0
    assert out_launch["ok"] is True
    assert out_launch["dry_run"] is True
    assert "launch-one" in out_launch["command"]

    # 4. transfer-swarm --fence ... --dry-run --json
    args_xfer = parser.parse_args(
        [
            "projects",
            "transfer-swarm",
            "--from-l0-cid",
            "cid-cli-1",
            "--to-project-id",
            "proj-cli",
            "--target-repo",
            str(repo),
            "--fence",
            "src/*.py",
            "--fence",
            "tests/*.py",
            "--summary",
            "CLI transfer test",
            "--dry-run",
            "--json",
        ]
    )
    rc_xfer = args_xfer.func(args_xfer)
    out_xfer = json.loads(capsys.readouterr().out)
    assert rc_xfer == 0
    assert out_xfer["ok"] is True
    assert out_xfer["cross_project_send_message_used"] is False
    assert out_xfer["disjoint_file_fences"] == ["src/*.py", "tests/*.py"]

    # 5. fail-closed exit code 1 on missing repo
    args_fail = parser.parse_args(["projects", "bootstrap", "--repo", str(tmp_path / "nope"), "--json"])
    rc_fail = args_fail.func(args_fail)
    out_fail = json.loads(capsys.readouterr().out)
    assert rc_fail == 1
    assert out_fail["ok"] is False
