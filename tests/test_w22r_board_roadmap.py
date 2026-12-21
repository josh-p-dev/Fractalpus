"""Unit and mocked-gh integration tests for W22r board roadmap sync.

Covers:
  1. Milestone list/create/close/assign, lookup, UTF-8-sig / stdin, `$` preservation.
  2. Project v2 sync: dry-run, idempotency, graceful missing-scope diagnostic.
  3. Deterministic Mermaid roadmap export & `--check` drift detection.
  4. `scripts/gh_board.py` CLI parser & dispatch, including hardened `create --title-file`.
"""
from __future__ import annotations

import io
import json
import pathlib
import re
import sys
from typing import Any
from unittest import mock

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from fractalpus import roadmap_sync  # noqa: E402
import gh_board  # noqa: E402

SAMPLE_REPO = "acme/demo"


def _make_fake_token() -> str:
    return "ghp_" + "x" * 36


# ---------------------------------------------------------------------------
# 1. read_text_arg & Milestone CRUD / Assignment
# ---------------------------------------------------------------------------


def test_read_text_arg_literal_and_errors() -> None:
    assert roadmap_sync.read_text_arg("hello $env $0.00", None, label="title") == "hello $env $0.00"
    with pytest.raises(ValueError):
        roadmap_sync.read_text_arg(None, None, label="title")
    with pytest.raises(ValueError):
        roadmap_sync.read_text_arg("lit", "some.txt", label="title")


def test_read_text_arg_file_utf8_sig_bom_safe(tmp_path: pathlib.Path) -> None:
    f = tmp_path / "title.txt"
    f.write_bytes("\ufeffWave $F$-gate ($100 / $0.00) $env".encode("utf-8"))
    result = roadmap_sync.read_text_arg(None, str(f), label="title")
    assert result == "Wave $F$-gate ($100 / $0.00) $env"
    assert not result.startswith("\ufeff")


def test_read_text_arg_stdin_bom_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = "\ufeffBody with $100 and $F$-gate\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    result = roadmap_sync.read_text_arg(None, "-", label="body")
    assert result.startswith("Body with $100 and $F$-gate")
    assert not result.startswith("\ufeff")


def test_list_milestones_calls_api_and_returns_list() -> None:
    seen: list[list[str]] = []

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        seen.append(args)
        return json.dumps([{"number": 1, "title": "M1", "state": "open"}])

    res = roadmap_sync.list_milestones(SAMPLE_REPO, state="open", runner=runner)
    assert len(res) == 1 and res[0]["number"] == 1
    assert any("milestones" in a and "state=open" in a for a in seen[0])


def test_find_milestone_by_number_and_exact_title() -> None:
    milestones = [
        {"number": 1, "title": "Alpha", "state": "open"},
        {"number": 2, "title": "Beta", "state": "closed"},
    ]

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        return json.dumps(milestones)

    assert roadmap_sync.find_milestone(SAMPLE_REPO, number=2, runner=runner)["title"] == "Beta"
    assert roadmap_sync.find_milestone(SAMPLE_REPO, title="Alpha", runner=runner)["number"] == 1

    with pytest.raises(ValueError):
        roadmap_sync.find_milestone(SAMPLE_REPO, runner=runner)
    with pytest.raises(ValueError):
        roadmap_sync.find_milestone(SAMPLE_REPO, number=999, runner=runner)
    with pytest.raises(ValueError):
        roadmap_sync.find_milestone(SAMPLE_REPO, title="Missing", runner=runner)


def test_find_milestone_ambiguous_title_raises() -> None:
    milestones = [
        {"number": 1, "title": "Dup", "state": "open"},
        {"number": 2, "title": "Dup", "state": "closed"},
    ]

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        return json.dumps(milestones)

    with pytest.raises(ValueError, match="(?i)ambiguous|multiple"):
        roadmap_sync.find_milestone(SAMPLE_REPO, title="Dup", runner=runner)


def test_create_milestone_preserves_dollar_tokens_in_stdin_json() -> None:
    captured: list[tuple[list[str], str | None]] = []
    dollar_title = "Ship $F$-gate ($100 / $0.00 / $env)"
    dollar_desc = "Budget $100 -> $0.00; keep $env and $F$-gate intact"

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        captured.append((args, stdin_text))
        return json.dumps({"number": 7, "title": dollar_title, "description": dollar_desc, "state": "open"})

    res = roadmap_sync.create_milestone(
        SAMPLE_REPO,
        title=dollar_title,
        description=dollar_desc,
        due_on="2027-01-15T00:00:00Z",
        runner=runner,
    )
    assert res["number"] == 7
    args, stdin_text = captured[0]
    assert "--input" in args and "-" in args
    assert stdin_text is not None
    payload = json.loads(stdin_text)
    assert payload["title"] == dollar_title
    assert payload["description"] == dollar_desc
    assert payload["due_on"] == "2027-01-15T00:00:00Z"


def test_close_milestone_patches_state_closed() -> None:
    captured: list[tuple[list[str], str | None]] = []

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        captured.append((args, stdin_text))
        if any("state=all" in a for a in args):
            return json.dumps([{"number": 4, "title": "M4", "state": "open"}])
        return json.dumps({"number": 4, "title": "M4", "state": "closed"})

    res = roadmap_sync.close_milestone(SAMPLE_REPO, title="M4", runner=runner)
    assert res["state"] == "closed"
    patch_args, patch_stdin = captured[-1]
    assert "PATCH" in patch_args
    assert json.loads(patch_stdin or "{}") == {"state": "closed"}


def test_assign_milestone_resolves_title_and_patches_issue() -> None:
    captured: list[tuple[list[str], str | None]] = []

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        captured.append((args, stdin_text))
        if any("state=all" in a for a in args):
            return json.dumps([{"number": 5, "title": "M5", "state": "open"}])
        return json.dumps({"number": 42, "milestone": {"number": 5}})

    res = roadmap_sync.assign_milestone(SAMPLE_REPO, issue_number=42, title="M5", runner=runner)
    assert res["milestone"]["number"] == 5
    patch_args, patch_stdin = captured[-1]
    assert f"repos/{SAMPLE_REPO}/issues/42" in patch_args
    assert json.loads(patch_stdin or "{}") == {"milestone": 5}


# ---------------------------------------------------------------------------
# 2. Project v2 Sync
# ---------------------------------------------------------------------------


def _sample_project_v2_gql_response(existing_issue_nums: list[int]) -> dict[str, Any]:
    return {
        "data": {
            "organization": {
                "projectV2": {
                    "id": "PVT_1",
                    "title": "Demo Roadmap",
                    "items": {
                        "nodes": [
                            {
                                "id": f"PVTI_{n}",
                                "content": {"id": f"I_{n}", "number": n, "title": f"Issue {n}"},
                            }
                            for n in existing_issue_nums
                        ]
                    },
                    "fields": {"nodes": []},
                }
            },
            "user": None,
        }
    }


def test_sync_project_v2_dry_run_makes_zero_mutations() -> None:
    calls: list[tuple[list[str], str | None]] = []
    issues = [
        {"id": "I_10", "number": 10, "title": "Epic 10", "state": "OPEN", "labels": [{"name": "type:epic"}]},
        {"id": "I_11", "number": 11, "title": "Epic 11", "state": "OPEN", "labels": [{"name": "type:epic"}]},
    ]

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        calls.append((args, stdin_text))
        if "milestones" in " ".join(args):
            return json.dumps([{"number": 1, "title": "M1", "state": "open"}])
        if args[:2] == ["issue", "list"]:
            return json.dumps(issues)
        if args[:2] == ["api", "graphql"]:
            return json.dumps(_sample_project_v2_gql_response([10]))
        return json.dumps({})

    res = roadmap_sync.sync_project_v2(SAMPLE_REPO, project_number=3, dry_run=True, runner=runner)
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["existing_count"] == 1
    assert len(res["planned_additions"]) == 1
    # No mutation GraphQL calls in dry-run mode
    for args, stdin_text in calls:
        if args[:2] == ["api", "graphql"] and stdin_text:
            assert "addProjectV2ItemById" not in stdin_text
            assert "updateProjectV2ItemFieldValue" not in stdin_text


def test_sync_project_v2_idempotent_skips_existing_adds_missing() -> None:
    mutations: list[str] = []
    issues = [
        {"id": "I_10", "number": 10, "title": "Epic 10", "state": "OPEN", "labels": [{"name": "type:epic"}]},
        {"id": "I_11", "number": 11, "title": "Epic 11", "state": "OPEN", "labels": [{"name": "type:epic"}]},
    ]

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        if "milestones" in " ".join(args):
            return json.dumps([])
        if args[:2] == ["issue", "list"]:
            return json.dumps(issues)
        if args[:2] == ["api", "graphql"]:
            if stdin_text and "addProjectV2ItemById" in stdin_text:
                mutations.append(stdin_text)
                return json.dumps({"data": {"addProjectV2ItemById": {"item": {"id": "PVTI_11"}}}})
            return json.dumps(_sample_project_v2_gql_response([10]))
        return json.dumps({})

    res = roadmap_sync.sync_project_v2(SAMPLE_REPO, project_number=3, dry_run=False, runner=runner)
    assert res["ok"] is True
    assert len(mutations) == 1
    assert "I_11" in mutations[0]
    assert "I_10" not in mutations[0]


def test_sync_project_v2_missing_scope_returns_structured_diagnostic() -> None:
    _ = _make_fake_token()

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        if "milestones" in " ".join(args):
            return json.dumps([])
        if args[:2] == ["issue", "list"]:
            return json.dumps([])
        if args[:2] == ["api", "graphql"]:
            raise RuntimeError(
                "gh api graphql failed: INSUFFICIENT_SCOPES Your token has not been granted the required scopes: read:project"
            )
        return json.dumps({})

    res = roadmap_sync.sync_project_v2(SAMPLE_REPO, project_number=3, runner=runner)
    assert res["ok"] is False
    assert res["missing_scope"] == "project"
    assert res["remediation"] == "gh auth refresh -s project"
    assert "error" in res


# ---------------------------------------------------------------------------
# 3. Deterministic Mermaid Roadmap Export & Drift Check
# ---------------------------------------------------------------------------


def _sample_roadmap_data() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    milestones = [
        {"number": 1, "title": "M1 [Core] \"Alpha\"", "state": "open", "open_issues": 1, "closed_issues": 1},
    ]
    issues = [
        {
            "number": 100,
            "title": "Mega <Core> [v1] \"Launch\"\nLine 2",
            "state": "OPEN",
            "labels": [{"name": "type:mega-epic"}, {"name": "status:in-progress"}],
            "milestone": {"number": 1, "title": "M1 [Core] \"Alpha\""},
            "url": f"https://github.com/{SAMPLE_REPO}/issues/100",
            "body": "",
        },
        {
            "number": 101,
            "title": "Epic $F$-gate",
            "state": "CLOSED",
            "labels": [{"name": "type:epic"}, {"name": "status:ready"}],
            "milestone": {"number": 1, "title": "M1 [Core] \"Alpha\""},
            "url": f"https://github.com/{SAMPLE_REPO}/issues/101",
            "body": "",
        },
    ]
    return milestones, issues


def test_render_roadmap_markdown_deterministic_and_valid_mermaid() -> None:
    milestones, issues = _sample_roadmap_data()
    md1 = roadmap_sync.render_roadmap_markdown(SAMPLE_REPO, milestones=milestones, issues=issues)
    md2 = roadmap_sync.render_roadmap_markdown(SAMPLE_REPO, milestones=milestones, issues=issues)
    assert md1 == md2
    assert "```mermaid" in md1
    assert "flowchart LR" in md1
    assert SAMPLE_REPO in md1

    # No timestamps (ISO 8601) or Windows drive paths
    assert not re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", md1)
    assert not re.search(r"[A-Za-z]:\\", md1)

    # Every node label in the mermaid block is quoted and free of raw newlines / unescaped <>
    m = re.search(r"```mermaid\s*\n(.*?)```", md1, re.DOTALL)
    assert m is not None
    mermaid_body = m.group(1)
    for line in mermaid_body.splitlines():
        s = line.strip()
        if not s or s.startswith("flowchart") or s.startswith("%%"):
            continue
        if "[" in s and "]" in s:
            assert '["' in s and '"]' in s


def test_export_roadmap_write_and_check_drift(tmp_path: pathlib.Path) -> None:
    milestones, issues = _sample_roadmap_data()
    out_file = tmp_path / "docs" / "ROADMAP.md"

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        if "milestones" in " ".join(args):
            return json.dumps(milestones)
        if args[:2] == ["issue", "list"]:
            return json.dumps(issues)
        return json.dumps([])

    # Missing file fails --check
    miss = roadmap_sync.export_roadmap(SAMPLE_REPO, out_path=out_file, check=True, runner=runner)
    assert miss["in_sync"] is False
    assert miss["exists"] is False

    # Normal write succeeds
    written = roadmap_sync.export_roadmap(SAMPLE_REPO, out_path=out_file, check=False, runner=runner)
    assert written["written"] is True
    assert out_file.exists()

    # Freshly written file passes --check
    ok = roadmap_sync.export_roadmap(SAMPLE_REPO, out_path=out_file, check=True, runner=runner)
    assert ok["in_sync"] is True
    assert ok["exists"] is True

    # Drifted file fails --check without overwriting
    out_file.write_text("# Drifted\n", encoding="utf-8")
    drifted = roadmap_sync.export_roadmap(SAMPLE_REPO, out_path=out_file, check=True, runner=runner)
    assert drifted["in_sync"] is False
    assert out_file.read_text(encoding="utf-8") == "# Drifted\n"


# ---------------------------------------------------------------------------
# 4. gh_board.py CLI Parser & Dispatch
# ---------------------------------------------------------------------------


def test_gh_board_parser_has_new_subcommands(tmp_path: pathlib.Path) -> None:
    parser = gh_board._build_parser()

    ns_list = parser.parse_args(["milestone", "list", "-R", SAMPLE_REPO, "--state", "all", "--json"])
    assert ns_list.state == "all" and ns_list.json is True

    ns_create = parser.parse_args(
        ["milestone", "create", "-R", SAMPLE_REPO, "--title", "M1", "--description", "Desc"]
    )
    assert ns_create.title == "M1" and ns_create.description == "Desc"

    ns_close = parser.parse_args(["milestone", "close", "-R", SAMPLE_REPO, "--number", "3"])
    assert ns_close.number == 3

    ns_assign = parser.parse_args(["milestone", "assign", "-R", SAMPLE_REPO, "--issue", "42", "--title", "M1"])
    assert ns_assign.issue == 42 and ns_assign.title == "M1"

    ns_proj = parser.parse_args(["project-sync", "-R", SAMPLE_REPO, "--project-number", "5", "--dry-run", "--json"])
    assert ns_proj.project_number == 5 and ns_proj.dry_run is True and ns_proj.json is True

    ns_exp = parser.parse_args(["roadmap-export", "-R", SAMPLE_REPO, "--out", str(tmp_path / "R.md"), "--check"])
    assert ns_exp.check is True


def test_gh_board_project_sync_missing_scope_returns_1(capsys: pytest.CaptureFixture[str]) -> None:
    with mock.patch.object(
        roadmap_sync,
        "sync_project_v2",
        return_value={
            "ok": False,
            "missing_scope": "project",
            "remediation": "gh auth refresh -s project",
            "error": "INSUFFICIENT_SCOPES",
        },
    ):
        rc = gh_board.main(["project-sync", "-R", SAMPLE_REPO, "--project-number", "5", "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["remediation"] == "gh auth refresh -s project"


def test_gh_board_roadmap_export_check_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    with mock.patch.object(
        roadmap_sync,
        "export_roadmap",
        return_value={"repo": SAMPLE_REPO, "out_path": "docs/ROADMAP.md", "in_sync": True, "exists": True},
    ):
        assert gh_board.main(["roadmap-export", "-R", SAMPLE_REPO, "--check", "--json"]) == 0
    _ = capsys.readouterr()

    with mock.patch.object(
        roadmap_sync,
        "export_roadmap",
        return_value={"repo": SAMPLE_REPO, "out_path": "docs/ROADMAP.md", "in_sync": False, "exists": True},
    ):
        assert gh_board.main(["roadmap-export", "-R", SAMPLE_REPO, "--check", "--json"]) == 1


def test_gh_board_create_hardened_title_file(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    title_file = tmp_path / "title.txt"
    dollar_title = "Epic $F$-gate ($100 / $0.00 / $env)"
    title_file.write_bytes(("\ufeff" + dollar_title).encode("utf-8"))

    calls: list[tuple[list[str], str | None]] = []

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        calls.append((args, stdin_text))
        if args[:2] == ["issue", "create"]:
            return f"https://github.com/{SAMPLE_REPO}/issues/99"
        if args[:2] == ["issue", "view"]:
            return json.dumps({
                "id": "I_99",
                "number": 99,
                "title": dollar_title,
                "labels": [],
                "url": f"https://github.com/{SAMPLE_REPO}/issues/99",
            })
        return ""

    with mock.patch.object(gh_board, "run_gh", side_effect=fake_run_gh):
        rc = gh_board.main([
            "create",
            "-R", SAMPLE_REPO,
            "--title-file", str(title_file),
            "--body", "Body $100",
        ])
    assert rc == 0
    create_args, create_stdin = calls[0]
    t_idx = create_args.index("--title")
    assert create_args[t_idx + 1] == dollar_title
    assert create_stdin == "Body $100"
    _ = capsys.readouterr()
