"""Unit tests for DR v2.15 GitHub Board fixes (Project v2 sync, transition_issue, pagination)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._sibling_loader import load_sibling_module

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "gh_board.py"


def _load_gh_board():
    return load_sibling_module("gh_board", base_dir=SCRIPT_PATH.parent, cache_name="gh_board_dr_v215_under_test")


# ---------------------------------------------------------------------------
# 1. Project v2 Status sync in cmd_transition & sync_issue_project_status
# ---------------------------------------------------------------------------


def test_cmd_transition_project_v2_sync_configured(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_gh_board()
    monkeypatch.setattr(mod, "resolve_repo", lambda explicit="": "acme/demo")
    monkeypatch.setattr(
        mod,
        "_load_org_config",
        lambda cwd=None: {"github": {"project_v2_number": 42, "project_v2_owner": "acme"}},
    )
    monkeypatch.setattr(
        mod,
        "_get_issue_node",
        lambda repo, issue_number: {"labels": [{"name": "status:ready"}]},
    )

    gh_calls: list[list[str]] = []
    monkeypatch.setattr(mod, "run_gh", lambda args, stdin_text=None: gh_calls.append(args) or "{}")

    gql_calls: list[tuple[str, dict[str, Any]]] = []

    def fake_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        gql_calls.append((query, variables or {}))
        if "projectV2(number:" in query:
            return {
                "data": {
                    "repository": {
                        "issue": {
                            "id": "I_123",
                            "projectItems": {"nodes": [{"id": "PVTI_1", "project": {"id": "PVT_42", "number": 42}}]},
                        }
                    },
                    "organization": {
                        "projectV2": {
                            "id": "PVT_42",
                            "field": {
                                "id": "PVTSSF_status",
                                "options": [
                                    {"id": "opt_ready", "name": "Ready"},
                                    {"id": "opt_prog", "name": "In Progress"},
                                ],
                            },
                        }
                    },
                }
            }
        if "updateProjectV2ItemFieldValue" in query:
            return {"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "PVTI_1"}}}}
        return {}

    monkeypatch.setattr(mod, "graphql", fake_graphql)

    rc = mod.main(["transition", "--issue", "17", "--status", "in-progress"])
    out = json.loads(capsys.readouterr().out.strip())

    assert rc == 0
    assert out["added"] == "status:in-progress"
    assert out["removed"] == ["status:ready"]
    assert out["project_v2_sync"]["ok"] is True
    assert out["project_v2_sync"]["project_number"] == 42
    assert out["project_v2_sync"]["status"] == "In Progress"
    assert len(gql_calls) == 2


def test_cmd_transition_project_v2_unconfigured(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_gh_board()
    monkeypatch.setattr(mod, "resolve_repo", lambda explicit="": "acme/demo")
    monkeypatch.setattr(mod, "_load_org_config", lambda cwd=None: {})
    monkeypatch.setattr(mod, "_get_issue_node", lambda repo, issue_number: {"labels": []})
    monkeypatch.setattr(mod, "run_gh", lambda args, stdin_text=None: "{}")

    rc = mod.main(["transition", "--issue", "18", "--status", "ready"])
    out = json.loads(capsys.readouterr().out.strip())

    assert rc == 0
    assert "project_v2_sync" not in out

    direct = mod.sync_issue_project_status("acme/demo", 18, "status:ready")
    assert direct["ok"] is False
    assert direct["skipped"] is True
    assert "not configured" in direct["warning"]


def test_cmd_transition_project_v2_offline_fail_soft(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_gh_board()
    monkeypatch.setattr(mod, "resolve_repo", lambda explicit="": "acme/demo")
    monkeypatch.setattr(mod, "_load_org_config", lambda cwd=None: {"github": {"project_v2_number": 7}})
    monkeypatch.setattr(mod, "_get_issue_node", lambda repo, issue_number: {"labels": []})
    monkeypatch.setattr(mod, "run_gh", lambda args, stdin_text=None: "{}")

    def offline_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        raise RuntimeError("network unreachable")

    monkeypatch.setattr(mod, "graphql", offline_graphql)

    rc = mod.main(["transition", "--issue", "19", "--status", "in-review"])
    out = json.loads(capsys.readouterr().out.strip())

    assert rc == 0
    assert out["added"] == "status:in-review"
    assert out["project_v2_sync"]["ok"] is False
    assert "network unreachable" in out["project_v2_sync"]["warning"]


def test_sync_issue_project_status_unmapped_option(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_gh_board()
    monkeypatch.setattr(mod, "_load_org_config", lambda cwd=None: {"github": {"project_v2_number": 7}})

    # Unmapped status label
    res1 = mod.sync_issue_project_status("acme/demo", 20, "status:custom-unknown")
    assert res1["ok"] is False
    assert "Unmapped status label" in res1["warning"]

    # Mapped label, but option missing in Project v2 field
    monkeypatch.setattr(
        mod,
        "graphql",
        lambda q, v=None: {
            "data": {
                "repository": {"issue": {"id": "I_20", "projectItems": {"nodes": []}}},
                "organization": {
                    "projectV2": {
                        "id": "PVT_7",
                        "field": {"id": "F_1", "options": [{"id": "opt_1", "name": "Todo"}]},
                    }
                },
            }
        },
    )
    res2 = mod.sync_issue_project_status("acme/demo", 20, "status:blocked")
    assert res2["ok"] is False
    assert "not found" in res2["warning"]


# ---------------------------------------------------------------------------
# 2. Callable transition_issue(...) helper without argparse.Namespace
# ---------------------------------------------------------------------------


def test_transition_issue_helper_idempotent_and_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_gh_board()
    monkeypatch.setattr(mod, "_load_org_config", lambda cwd=None: {})

    calls: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> str:
        calls.append(cmd)
        if cmd[:2] == ["issue", "view"]:
            return json.dumps({"labels": [{"name": "status:in-progress"}, {"name": "type:task"}]})
        return "{}"

    dry = mod.transition_issue("acme/demo", 55, "in-review", dry_run=True, runner=fake_runner)
    assert dry["dry_run"] is True
    assert dry["action"] == "transition"
    assert dry["added"] == "status:in-review"
    assert calls == []

    res = mod.transition_issue("acme/demo", 55, "in-review", comment="Ready for review", runner=fake_runner)
    assert res["repo"] == "acme/demo"
    assert res["issue"] == 55
    assert res["added"] == "status:in-review"
    assert res["removed"] == ["status:in-progress"]
    assert any(c[:2] == ["issue", "edit"] for c in calls)
    assert any(c[:2] == ["issue", "comment"] for c in calls)


# ---------------------------------------------------------------------------
# 3. Pagination (--paginate / _parse_paginated_json_list / fetch_paginated_issues)
# ---------------------------------------------------------------------------


def test_parse_paginated_json_list_handles_concatenated_arrays() -> None:
    mod = _load_gh_board()
    assert mod._parse_paginated_json_list("") == []
    assert mod._parse_paginated_json_list('[{"id": 1}]') == [{"id": 1}]
    assert mod._parse_paginated_json_list('[{"id": 1}]\n[{"id": 2}, {"id": 3}]') == [
        {"id": 1},
        {"id": 2},
        {"id": 3},
    ]


def test_cmd_board_paginates_and_filters_prs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_gh_board()
    monkeypatch.setattr(mod, "resolve_repo", lambda explicit="": "acme/demo")
    monkeypatch.setattr(mod, "_load_org_config", lambda cwd=None: {})

    seen_cmds: list[list[str]] = []

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        seen_cmds.append(args)
        page1 = json.dumps([{"number": 1, "title": "Issue 1", "labels": [{"name": "status:ready"}]}])
        page2 = json.dumps([
            {"number": 2, "title": "PR 2", "labels": [], "pull_request": {"url": "..."}},
            {"number": 3, "title": "Issue 3", "labels": [{"name": "status:in-progress"}]},
        ])
        return f"{page1}\n{page2}"

    monkeypatch.setattr(mod, "run_gh", fake_run_gh)

    rc = mod.main(["board", "--format", "json", "--summary"])
    out = json.loads(capsys.readouterr().out.strip())

    assert rc == 0
    assert any("--paginate" in c for c in seen_cmds)
    assert out["open"] == 2
    assert out["ready"] == 1
    assert out["active"] == 1


def test_ensure_plan_labels_uses_paginate(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_gh_board()
    seen_cmds: list[list[str]] = []

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        seen_cmds.append(args)
        if args[:2] == ["label", "list"]:
            return json.dumps([{"name": f"lbl-{i}"} for i in range(500)])
        if args[:2] == ["api", "--paginate"]:
            return '[{"name": "status:ready"}]\n[{"name": "type:task"}]'
        return ""

    monkeypatch.setattr(mod, "run_gh", fake_run_gh)
    mod.ensure_plan_labels("acme/demo", ["status:ready", "type:task", "priority:p1"])

    assert any(c[:2] == ["api", "--paginate"] and "labels" in c[2] for c in seen_cmds)
    create_cmds = [c for c in seen_cmds if c[:2] == ["label", "create"]]
    assert len(create_cmds) == 1
    assert create_cmds[0][2] == "priority:p1"


def test_fetch_audit_data_uses_paginated_issues_and_pulls(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_gh_board()
    monkeypatch.setattr(mod, "fetch_paginated_issues", lambda repo: [{"number": 10, "labels": []}])

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        if args[:2] == ["pr", "list"]:
            return json.dumps([{"number": i} for i in range(100)])
        if "--paginate" in args:
            return '[{"number": 100}]\n[{"number": 101}]'
        return "[]"

    monkeypatch.setattr(mod, "run_gh", fake_run_gh)

    res = mod._fetch_audit_data("acme/demo", use_cursor_pagination=True)
    issues, prs = res[0], res[1]
    assert len(issues) == 1
    assert [p["number"] for p in prs] == [100, 101]
