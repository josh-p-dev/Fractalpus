"""Behavioral edge-case tests for fractalpus.board_cells.subissues and wave_plan."""

from __future__ import annotations

import json

import pytest

from fractalpus.board_cells import subissues, wave_plan


class TestBuildAddSubissueMutation:
    @pytest.mark.parametrize("parent_id", ["", "   ", None, 123])
    def test_rejects_empty_or_non_string_parent_id(self, parent_id: object) -> None:
        with pytest.raises(ValueError):
            subissues.build_add_subissue_mutation(parent_id, "C_1")  # type: ignore[arg-type]

    @pytest.mark.parametrize("child_id", ["", "   ", None, 456])
    def test_rejects_empty_or_non_string_child_id(self, child_id: object) -> None:
        with pytest.raises(ValueError):
            subissues.build_add_subissue_mutation("P_1", child_id)  # type: ignore[arg-type]

    def test_rejects_self_linking(self) -> None:
        with pytest.raises(ValueError):
            subissues.build_add_subissue_mutation(" I_same ", "I_same")

    def test_valid_mutation_builds_expected_query_and_variables(self) -> None:
        mut = subissues.build_add_subissue_mutation(" P_1 ", " C_2 ", replace_parent=True)
        assert "addSubIssue" in mut["query"]
        assert "replaceParent: true" in mut["query"]
        assert mut["variables"] == {"parentId": "P_1", "childId": "C_2"}

        mut_default = subissues.build_add_subissue_mutation("P_1", "C_2")
        assert "replaceParent: false" in mut_default["query"]


class TestGetIssueNode:
    @pytest.mark.parametrize("repo", ["", "owneronly", "/name", "owner/", "a/b/c"])
    def test_rejects_invalid_repo_format(self, repo: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(subissues, "run_gh", lambda *_a, **_kw: "{}")
        with pytest.raises(ValueError):
            subissues._get_issue_node(repo, 1)

    @pytest.mark.parametrize("num", [0, -1, True, False])
    def test_rejects_non_positive_or_bool_issue_number(
        self, num: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(subissues, "run_gh", lambda *_a, **_kw: "{}")
        with pytest.raises(ValueError):
            subissues._get_issue_node("org/repo", num)

    @pytest.mark.parametrize(
        "payload",
        [
            [],
            {},
            {"id": "", "number": 1},
            {"id": "I_1"},
            {"id": "I_1", "number": 0},
            {"id": "I_1", "number": True},
        ],
    )
    def test_rejects_malformed_json_payload(
        self, payload: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(subissues, "run_gh", lambda *_a, **_kw: json.dumps(payload))
        with pytest.raises(ValueError):
            subissues._get_issue_node("org/repo", 1)

    def test_returns_valid_issue_node(self, monkeypatch: pytest.MonkeyPatch) -> None:
        expected = {"id": "I_42", "number": 42, "title": "Valid", "labels": [], "url": "https://example.invalid/42"}
        monkeypatch.setattr(subissues, "run_gh", lambda *_a, **_kw: json.dumps(expected))
        assert subissues._get_issue_node("org/repo", 42) == expected


class TestLinkSubissue:
    @pytest.mark.parametrize(
        ("parent_id", "child_id"),
        [("", "C_1"), ("P_1", ""), ("   ", "C_1"), ("SAME", " SAME ")],
    )
    def test_rejects_empty_or_self_linked_node_ids(self, parent_id: str, child_id: str) -> None:
        with pytest.raises(ValueError):
            subissues.link_subissue(
                parent_id,
                child_id,
                epic_number=1,
                child_number=2,
                gql=lambda *_a, **_kw: {},
            )

    @pytest.mark.parametrize(
        ("epic_number", "child_number"),
        [(0, 2), (1, 0), (-1, 2), (True, 2), (1, False), (5, 5)],
    )
    def test_rejects_invalid_or_self_linked_issue_numbers(
        self, epic_number: int, child_number: int
    ) -> None:
        with pytest.raises(ValueError):
            subissues.link_subissue(
                "P_1",
                "C_2",
                epic_number=epic_number,
                child_number=child_number,
                gql=lambda *_a, **_kw: {},
            )

    def test_handles_non_dict_graphql_error_entries(self) -> None:
        def fake_gql(_q: str, _v: dict[str, object]) -> dict[str, object]:
            return {"errors": ["raw failure", {"message": "structured failure"}]}

        with pytest.raises(RuntimeError, match="raw failure") as exc_info:
            subissues.link_subissue("P_1", "C_2", epic_number=1, child_number=2, gql=fake_gql)
        assert "structured failure" in str(exc_info.value)

    def test_raises_on_parent_conflict_with_different_parent_id(self) -> None:
        calls = 0

        def fake_gql(_q: str, _v: dict[str, object]) -> dict[str, object]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"errors": [{"message": "Sub-issue already has a parent"}]}
            return {"data": {"childNode": {"parent": {"id": "OTHER_P", "number": 1}}}}

        with pytest.raises(RuntimeError, match="OTHER_P"):
            subissues.link_subissue("P_1", "C_2", epic_number=1, child_number=2, gql=fake_gql)

    def test_raises_on_parent_conflict_with_different_parent_number(self) -> None:
        calls = 0

        def fake_gql(_q: str, _v: dict[str, object]) -> dict[str, object]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"errors": [{"message": "Sub-issue already has a parent"}]}
            return {"data": {"childNode": {"parent": {"id": "P_1", "number": 99}}}}

        with pytest.raises(RuntimeError, match="#99"):
            subissues.link_subissue("P_1", "C_2", epic_number=1, child_number=2, gql=fake_gql)

    def test_returns_already_linked_when_conflict_matches_requested_parent(self) -> None:
        calls = 0

        def fake_gql(_q: str, _v: dict[str, object]) -> dict[str, object]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"errors": [{"message": "Sub-issue already has a parent"}]}
            return {"data": {"childNode": {"parent": {"id": "P_1", "number": 1}}}}

        res = subissues.link_subissue("P_1", "C_2", epic_number=1, child_number=2, gql=fake_gql)
        assert res == {"linked": True, "already_linked": True}


class TestFetchNativeLinks:
    @pytest.mark.parametrize("repo", ["", "invalid", "/repo", "owner/", "a/b/c"])
    def test_parent_links_returns_empty_on_invalid_repo(self, repo: str) -> None:
        assert subissues.fetch_native_parent_links(repo, [1, 2]) == {}

    @pytest.mark.parametrize("nums", [[], [0, -1, True, False]])
    def test_parent_links_returns_empty_on_empty_or_invalid_numbers(self, nums: list[int]) -> None:
        assert subissues.fetch_native_parent_links("org/repo", nums) == {}

    def test_parent_links_parses_valid_graphql_payload(self) -> None:
        def fake_runner(_cmd: list[str], stdin_text: str = "") -> str:
            assert "i_2" in stdin_text
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "i_2": {"parent": {"number": 1}},
                            "i_3": {"parent": None},
                        }
                    }
                }
            )

        assert subissues.fetch_native_parent_links("org/repo", [2, 3], runner=fake_runner) == {2: 1}

    @pytest.mark.parametrize("repo", ["", "invalid", "/repo", "owner/", "a/b/c"])
    def test_subissues_returns_empty_on_invalid_repo(self, repo: str) -> None:
        assert subissues.fetch_native_subissues(repo, [1]) == {}

    @pytest.mark.parametrize("nums", [[], [0, -1, True, False]])
    def test_subissues_returns_empty_on_empty_or_invalid_numbers(self, nums: list[int]) -> None:
        assert subissues.fetch_native_subissues("org/repo", nums) == {}

    def test_subissues_parses_valid_graphql_payload(self) -> None:
        def fake_runner(_cmd: list[str], stdin_text: str = "") -> str:
            assert "i_1" in stdin_text
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "i_1": {
                                "subIssues": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {"number": 2, "state": "OPEN"},
                                        {"number": 2, "state": "OPEN"},
                                        {"number": 3, "state": "closed"},
                                    ],
                                }
                            }
                        }
                    }
                }
            )

        result = subissues.fetch_native_subissues("org/repo", [1], runner=fake_runner)
        assert result == {1: [{"number": 2, "state": "OPEN"}, {"number": 3, "state": "CLOSED"}]}


class TestValidateWavePlan:
    @pytest.mark.parametrize("bad_root", [[], "plan", 42, None])
    def test_rejects_non_dict_root(self, bad_root: object) -> None:
        errs = wave_plan.validate_wave_plan(bad_root)
        assert errs

    @pytest.mark.parametrize("field", ["key", "title", "status", "body", "milestone"])
    def test_rejects_non_string_entry_fields(self, field: str) -> None:
        entry: dict[str, object] = {"key": "e1", "title": "Epic 1"}
        entry[field] = 123
        errs = wave_plan.validate_wave_plan({"epics": [entry]})
        assert errs

    def test_rejects_duplicate_key(self) -> None:
        plan = {
            "epics": [
                {"key": "dup", "title": "First"},
                {"key": "dup", "title": "Second"},
            ]
        }
        errs = wave_plan.validate_wave_plan(plan)
        assert any("duplicate key" in e for e in errs)

    def test_rejects_duplicate_existing_issue(self) -> None:
        plan = {
            "epics": [
                {"key": "e1", "existing_issue": 10},
                {"key": "e2", "existing_issue": 10},
            ]
        }
        errs = wave_plan.validate_wave_plan(plan)
        assert any("existing_issue" in e for e in errs)

    @pytest.mark.parametrize("bad_ex", [True, False, -1])
    def test_rejects_bool_or_non_positive_existing_issue(self, bad_ex: int) -> None:
        plan = {"epics": [{"key": "e1", "title": "Epic", "existing_issue": bad_ex}]}
        errs = wave_plan.validate_wave_plan(plan)
        assert any("existing_issue" in e for e in errs)

    def test_rejects_invalid_status(self) -> None:
        plan = {"epics": [{"key": "e1", "title": "Epic", "status": "definitely-not-a-status"}]}
        errs = wave_plan.validate_wave_plan(plan)
        assert any("invalid status" in e for e in errs)

    @pytest.mark.parametrize("bad_repo", [123, "owneronly", "/repo", "owner/", "a/b/c"])
    def test_rejects_malformed_repo(self, bad_repo: object) -> None:
        errs = wave_plan.validate_wave_plan({"repo": bad_repo, "epics": []})
        assert errs

    def test_accepts_valid_plan_round_trip(self) -> None:
        plan = {
            "repo": "org/repo",
            "epics": [
                {
                    "key": "e1",
                    "title": "Epic One",
                    "body": "Overview",
                    "milestone": "v1.0",
                    "labels": ["type:epic"],
                    "sub_issues": [
                        {
                            "key": "s1",
                            "title": "Sub One",
                            "labels": ["type:task"],
                        }
                    ],
                }
            ],
            "standalone_issues": [{"key": "st1", "existing_issue": 5}],
        }
        assert wave_plan.validate_wave_plan(plan) == []


class TestEnsureParentEpicBody:
    @pytest.mark.parametrize("bad_num", [True, False, 0, -5])
    def test_rejects_bool_or_non_positive_epic_number(self, bad_num: int) -> None:
        with pytest.raises(ValueError):
            wave_plan.ensure_parent_epic_body("hello", bad_num)

    def test_prepends_once_without_duplicating(self) -> None:
        once = wave_plan.ensure_parent_epic_body("Details here.", 7)
        assert once.startswith("Parent Epic: #7\n\nDetails here.")
        twice = wave_plan.ensure_parent_epic_body(once, 7)
        assert twice == once


class TestEnsurePlanLabels:
    def test_rejects_empty_repo(self) -> None:
        with pytest.raises(ValueError):
            wave_plan.ensure_plan_labels("", ["type:epic"], runner=lambda *_a, **_kw: "[]")

    def test_rejects_non_list_json_response(self) -> None:
        with pytest.raises(ValueError):
            wave_plan.ensure_plan_labels("org/repo", ["type:epic"], runner=lambda *_a, **_kw: "{}")


class TestApplyWavePlan:
    def test_rejects_empty_repo(self) -> None:
        with pytest.raises(ValueError):
            wave_plan.apply_wave_plan({"epics": []}, repo="")

    def test_rejects_bool_existing_issue(self) -> None:
        plan = {"epics": [{"key": "e1", "title": "Epic", "existing_issue": True}]}
        with pytest.raises(ValueError):
            wave_plan.apply_wave_plan(plan, repo="org/repo", dry_run=True)

    def test_dry_run_for_valid_plan(self) -> None:
        plan = {
            "epics": [
                {
                    "key": "e1",
                    "title": "Epic One",
                    "sub_issues": [{"key": "s1", "title": "Sub One"}],
                }
            ]
        }
        res = wave_plan.apply_wave_plan(plan, repo="org/repo", dry_run=True)
        assert res["dry_run"] is True
        assert res["repo"] == "org/repo"
        assert res["id_map"] == {"e1": None, "s1": None}
        assert [op["op"] for op in res["planned_ops"]] == [
            "create_epic",
            "create_sub_issue",
            "link_sub_issue",
        ]

    def test_fails_cleanly_on_malformed_issue_create_url(self) -> None:
        plan = {"epics": [{"key": "e1", "title": "Epic One"}]}

        def fake_runner(cmd: list[str], stdin_text: str = "") -> str:
            if cmd[:2] == ["issue", "create"]:
                return "https://github.com/org/repo/issues/not-a-number"
            return "[]"

        with pytest.raises(ValueError):
            wave_plan.apply_wave_plan(
                plan,
                repo="org/repo",
                dry_run=False,
                preflight_labels=False,
                runner=fake_runner,
            )
