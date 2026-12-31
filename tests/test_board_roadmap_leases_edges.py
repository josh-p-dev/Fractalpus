"""Edge-case and behavioral tests for project_roadmap and relations_and_leases."""
from __future__ import annotations

import argparse
import json
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.board_cells import project_roadmap, relations_and_leases


def _patch_facade(monkeypatch: pytest.MonkeyPatch, target_mod: Any, mapping: dict[str, Any]) -> None:
    orig = target_mod._facade_attr

    def _fake(name: str, default: Any) -> Any:
        if name in mapping:
            return mapping[name]
        return orig(name, default)

    monkeypatch.setattr(target_mod, "_facade_attr", _fake)


def _ns(**kwargs: Any) -> argparse.Namespace:
    return argparse.Namespace(**kwargs)


# ---------------------------------------------------------------------------
# project_roadmap.py: cmd_milestone
# ---------------------------------------------------------------------------


def test_cmd_milestone_rejects_empty_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_facade(monkeypatch, project_roadmap, {"resolve_repo": lambda _r: "   "})
    args = _ns(repo="", milestone_action="list", state="open", json=False)
    with pytest.raises(ValueError):
        project_roadmap.cmd_milestone(args)


@pytest.mark.parametrize("bad_result", [{"not": "a list"}, "oops", 123, ["not-a-dict"]])
def test_cmd_milestone_list_rejects_malformed_result(
    monkeypatch: pytest.MonkeyPatch,
    bad_result: Any,
) -> None:
    stub = SimpleNamespace(list_milestones=lambda _repo, state="open": bad_result)
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub},
    )
    args = _ns(repo="org/repo", milestone_action="list", state="open", json=False)
    with pytest.raises(ValueError):
        project_roadmap.cmd_milestone(args)


def test_cmd_milestone_list_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = [{"number": 1, "state": "open", "title": "v1.0"}]
    stub = SimpleNamespace(list_milestones=lambda _repo, state="open": rows)
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub},
    )
    args = _ns(repo="org/repo", milestone_action="list", state="open", json=False)
    assert project_roadmap.cmd_milestone(args) == 0
    assert "#1 [open] v1.0" in capsys.readouterr().out


def test_cmd_milestone_create_rejects_empty_title(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = SimpleNamespace(read_text_arg=lambda _v, _f, label="": "   ")
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub},
    )
    args = _ns(
        repo="org/repo",
        milestone_action="create",
        title="  ",
        title_file=None,
        description=None,
        body_file=None,
        due_on=None,
        json=False,
    )
    with pytest.raises(ValueError):
        project_roadmap.cmd_milestone(args)


@pytest.mark.parametrize(
    "bad_result",
    ["not-a-dict", {}, {"number": 0}, {"number": -2}, {"number": True}, {"number": "5"}],
)
def test_cmd_milestone_create_rejects_malformed_result(
    monkeypatch: pytest.MonkeyPatch,
    bad_result: Any,
) -> None:
    stub = SimpleNamespace(
        read_text_arg=lambda v, _f, label="": v or "",
        create_milestone=lambda _repo, **_kw: bad_result,
    )
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub},
    )
    args = _ns(
        repo="org/repo",
        milestone_action="create",
        title="Sprint 1",
        title_file=None,
        description=None,
        body_file=None,
        due_on=None,
        json=False,
    )
    with pytest.raises(ValueError):
        project_roadmap.cmd_milestone(args)


def test_cmd_milestone_create_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stub = SimpleNamespace(
        read_text_arg=lambda v, _f, label="": v or "",
        create_milestone=lambda _repo, **_kw: {"number": 7, "title": "Sprint 1"},
    )
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub},
    )
    args = _ns(
        repo="org/repo",
        milestone_action="create",
        title="Sprint 1",
        title_file=None,
        description="desc",
        body_file=None,
        due_on=None,
        json=False,
    )
    assert project_roadmap.cmd_milestone(args) == 0
    assert "Created milestone #7: Sprint 1" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("number", "title"),
    [(None, None), (None, "   "), (True, None), (0, None), (-3, None)],
)
def test_cmd_milestone_close_rejects_invalid_selector(
    monkeypatch: pytest.MonkeyPatch,
    number: Any,
    title: Any,
) -> None:
    stub = SimpleNamespace(close_milestone=lambda _repo, **_kw: {"number": 1, "title": "x"})
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub},
    )
    args = _ns(repo="org/repo", milestone_action="close", number=number, title=title, json=False)
    with pytest.raises(ValueError):
        project_roadmap.cmd_milestone(args)


def test_cmd_milestone_close_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stub = SimpleNamespace(close_milestone=lambda _repo, **_kw: {"number": 3, "title": "M3"})
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub},
    )
    args = _ns(repo="org/repo", milestone_action="close", number=3, title=None, json=False)
    assert project_roadmap.cmd_milestone(args) == 0
    assert "Closed milestone #3: M3" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("issue", "number", "title"),
    [(0, 1, None), (True, 1, None), (-1, 1, None), (10, None, None), (10, False, None), (10, 0, None)],
)
def test_cmd_milestone_assign_rejects_invalid_args(
    monkeypatch: pytest.MonkeyPatch,
    issue: Any,
    number: Any,
    title: Any,
) -> None:
    stub = SimpleNamespace(assign_milestone=lambda _repo, **_kw: {"milestone": {"number": 1, "title": "M1"}})
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub},
    )
    args = _ns(
        repo="org/repo",
        milestone_action="assign",
        issue=issue,
        number=number,
        title=title,
        json=False,
    )
    with pytest.raises(ValueError):
        project_roadmap.cmd_milestone(args)


def test_cmd_milestone_assign_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stub = SimpleNamespace(assign_milestone=lambda _repo, **_kw: {"milestone": {"number": 2, "title": "M2"}})
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub},
    )
    args = _ns(repo="org/repo", milestone_action="assign", issue=42, number=2, title=None, json=False)
    assert project_roadmap.cmd_milestone(args) == 0
    assert "Assigned issue #42 to milestone #2: M2" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# project_roadmap.py: cmd_project_sync & cmd_roadmap_export
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_num", [0, -1, True, False, "3", None])
def test_cmd_project_sync_rejects_invalid_project_number(
    monkeypatch: pytest.MonkeyPatch,
    bad_num: Any,
) -> None:
    stub = SimpleNamespace(sync_project_v2=lambda _repo, **_kw: {"ok": True})
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub},
    )
    args = _ns(repo="org/repo", project_number=bad_num, owner=None, dry_run=True, json=False)
    with pytest.raises(ValueError):
        project_roadmap.cmd_project_sync(args)


def test_cmd_project_sync_rejects_non_dict_result(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = SimpleNamespace(sync_project_v2=lambda _repo, **_kw: ["bad"])
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub},
    )
    args = _ns(repo="org/repo", project_number=1, owner=None, dry_run=True, json=False)
    with pytest.raises(ValueError):
        project_roadmap.cmd_project_sync(args)


def test_cmd_project_sync_ok_false_and_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_fail = SimpleNamespace(sync_project_v2=lambda _repo, **_kw: {"ok": False, "error": "boom"})
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub_fail},
    )
    args = _ns(repo="org/repo", project_number=1, owner=None, dry_run=False, json=False)
    assert project_roadmap.cmd_project_sync(args) == 1

    stub_ok = SimpleNamespace(
        sync_project_v2=lambda _repo, **_kw: {
            "ok": True,
            "dry_run": True,
            "project_number": 1,
            "owner": "org",
            "planned_additions": [],
            "planned_status_updates": [],
        }
    )
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub_ok},
    )
    assert project_roadmap.cmd_project_sync(args) == 0


def test_cmd_roadmap_export_rejects_non_dict_result(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = SimpleNamespace(export_roadmap=lambda _repo, **_kw: "bad")
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub},
    )
    args = _ns(repo="org/repo", out="ROADMAP.md", check=False, json=False)
    with pytest.raises(ValueError):
        project_roadmap.cmd_roadmap_export(args)


def test_cmd_roadmap_export_check_requires_strict_bool_true(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_truthy_str = SimpleNamespace(
        export_roadmap=lambda _repo, **_kw: {"in_sync": "true", "out_path": "ROADMAP.md", "reason": "bad"}
    )
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub_truthy_str},
    )
    args = _ns(repo="org/repo", out="ROADMAP.md", check=True, json=False)
    assert project_roadmap.cmd_roadmap_export(args) == 1

    stub_true = SimpleNamespace(
        export_roadmap=lambda _repo, **_kw: {"in_sync": True, "out_path": "ROADMAP.md"}
    )
    _patch_facade(
        monkeypatch,
        project_roadmap,
        {"resolve_repo": lambda _r: "org/repo", "roadmap_sync": stub_true},
    )
    assert project_roadmap.cmd_roadmap_export(args) == 0


# ---------------------------------------------------------------------------
# relations_and_leases.py: relations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_kind", ["", "unknown", "parent_of"])
def test_format_relation_entry_rejects_invalid_kind(bad_kind: str) -> None:
    with pytest.raises(ValueError):
        relations_and_leases.format_relation_entry(bad_kind, 5)


@pytest.mark.parametrize("bad_target", [0, -1, True, False, "5"])
def test_format_relation_entry_rejects_invalid_target(bad_target: Any) -> None:
    with pytest.raises(ValueError):
        relations_and_leases.format_relation_entry("depends_on", bad_target)


def test_parse_issue_relations_dedup_and_strict() -> None:
    text = (
        "<!-- fractalpus:relation kind=depends_on target=#10 -->\n"
        "<!-- fractalpus:relation kind=depends_on target=#10 -->\n"
        "<!-- fractalpus:relation kind=bogus target=#11 -->\n"
        "<!-- fractalpus:relation kind=blocks target=#0 -->\n"
    )
    assert relations_and_leases.parse_issue_relations(text) == [{"kind": "depends_on", "target": 10}]
    with pytest.raises(ValueError):
        relations_and_leases.parse_issue_relations(text, strict=True)


def test_relate_issues_validation_and_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def _runner(cmd: list[str], stdin_text: str | None = None) -> str:
        calls.append(cmd)
        if cmd[:2] == ["issue", "view"]:
            return json.dumps({"id": f"node_{cmd[2]}", "number": int(cmd[2])})
        return ""

    with pytest.raises(ValueError):
        relations_and_leases.relate_issues("   ", 1, 2, "depends_on", runner=_runner)
    with pytest.raises(ValueError):
        relations_and_leases.relate_issues("org/repo", 2, 2, "depends_on", runner=_runner)
    with pytest.raises(ValueError):
        relations_and_leases.relate_issues("org/repo", True, 2, "depends_on", runner=_runner)
    with pytest.raises(ValueError):
        relations_and_leases.relate_issues("org/repo", 1, 0, "depends_on", runner=_runner)

    def _bad_view_runner(cmd: list[str], stdin_text: str | None = None) -> str:
        if cmd[:2] == ["issue", "view"]:
            return json.dumps({"number": int(cmd[2])})
        return ""

    with pytest.raises(ValueError):
        relations_and_leases.relate_issues(
            "org/repo",
            1,
            2,
            "portfolio_child",
            link_native=True,
            runner=_bad_view_runner,
        )

    linked: list[tuple[str, str]] = []
    _patch_facade(
        monkeypatch,
        relations_and_leases,
        {
            "link_subissue": lambda parent_id, child_id, **_kw: linked.append((parent_id, child_id)),
        },
    )
    res = relations_and_leases.relate_issues(
        "org/repo",
        1,
        2,
        "portfolio_child",
        link_native=True,
        runner=_runner,
    )
    assert res["related"] is True
    assert res["native_linked"] is True
    assert linked == [("node_1", "node_2")]


# ---------------------------------------------------------------------------
# relations_and_leases.py: lease comments
# ---------------------------------------------------------------------------


def test_lease_comment_round_trip_and_strict_parsing() -> None:
    with pytest.raises(ValueError):
        relations_and_leases.format_lease_comment(["not", "a", "dict"])  # type: ignore[arg-type]

    payload = {"owner": "agent-a", "branch": "feat/x", "status": "active"}
    formatted = relations_and_leases.format_lease_comment(payload)
    assert relations_and_leases.parse_lease_comments(formatted) == [payload]

    corrupt = "<!-- fractalpus:lease {bad json} -->"
    assert relations_and_leases.parse_lease_comments(corrupt) == []
    with pytest.raises(ValueError):
        relations_and_leases.parse_lease_comments(corrupt, strict=True)

    non_dict = "<!-- fractalpus:lease [1,2,3] -->"
    assert relations_and_leases.parse_lease_comments(non_dict) == []
    with pytest.raises(ValueError):
        relations_and_leases.parse_lease_comments(non_dict, strict=True)


def test_lease_comment_crud_validation() -> None:
    with pytest.raises(ValueError):
        relations_and_leases.list_issue_lease_comments("", runner=lambda *_a, **_kw: "[]")

    with pytest.raises(ValueError):
        relations_and_leases.create_issue_lease_comment("", 1, "body", runner=lambda *_a, **_kw: "{}")
    with pytest.raises(ValueError):
        relations_and_leases.create_issue_lease_comment("org/repo", True, "body", runner=lambda *_a, **_kw: "{}")
    with pytest.raises(ValueError):
        relations_and_leases.create_issue_lease_comment("org/repo", 1, "   ", runner=lambda *_a, **_kw: "{}")
    with pytest.raises(ValueError):
        relations_and_leases.create_issue_lease_comment("org/repo", 1, "body", runner=lambda *_a, **_kw: '{"id": 0}')
    assert (
        relations_and_leases.create_issue_lease_comment(
            "org/repo", 1, "body", runner=lambda *_a, **_kw: '{"id": 99}'
        )
        == 99
    )

    with pytest.raises(ValueError):
        relations_and_leases.update_issue_lease_comment("", 99, "body", runner=lambda *_a, **_kw: "{}")
    with pytest.raises(ValueError):
        relations_and_leases.update_issue_lease_comment("org/repo", 0, "body", runner=lambda *_a, **_kw: "{}")
    with pytest.raises(ValueError):
        relations_and_leases.update_issue_lease_comment("org/repo", 99, "", runner=lambda *_a, **_kw: "{}")

    with pytest.raises(ValueError):
        relations_and_leases.delete_issue_lease_comment("", 99, runner=lambda *_a, **_kw: "")
    with pytest.raises(ValueError):
        relations_and_leases.delete_issue_lease_comment("org/repo", False, runner=lambda *_a, **_kw: "")
    assert relations_and_leases.delete_issue_lease_comment("org/repo", 99, runner=lambda *_a, **_kw: "") is True


# ---------------------------------------------------------------------------
# relations_and_leases.py: evaluate_peer_swarm_lanes
# ---------------------------------------------------------------------------


def test_evaluate_peer_swarm_lanes_zero_min_and_filtering() -> None:
    issues = [
        {"number": 1, "title": "Docs cleanup", "labels": [{"name": "team:a"}, {"name": "documentation"}]},
        {"number": 2, "title": "Chore bump", "labels": [{"name": "team:a"}, {"name": "chore"}]},
        {"number": 3, "title": "Hygiene fix", "labels": [{"name": "team:a"}, {"name": "type:hygiene"}]},
        {"number": 4, "title": "Real feature", "labels": [{"name": "team:a"}, {"name": "type:feature"}]},
    ]
    report_zero = relations_and_leases.evaluate_peer_swarm_lanes(
        issues=[],
        peer_swarms=[{"name": "alpha", "owner_label": "team:a", "min_ready_feature_tickets": 0}],
    )
    assert report_zero[0]["min_ready_feature_tickets"] == 0
    assert report_zero[0]["healthy"] is True

    report_feat = relations_and_leases.evaluate_peer_swarm_lanes(
        issues=issues,
        peer_swarms=[{"name": "alpha", "owner_label": "team:a", "min_ready_feature_tickets": 1}],
    )
    assert report_feat[0]["feature_count"] == 1
    assert report_feat[0]["healthy"] is True

    for bad_min in (-1, True, False, "2"):
        with pytest.raises(ValueError):
            relations_and_leases.evaluate_peer_swarm_lanes(
                issues=[],
                peer_swarms=[{"name": "alpha", "owner_label": "team:a", "min_ready_feature_tickets": bad_min}],
            )
