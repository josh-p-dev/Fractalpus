"""Unit tests for scripts/merge_train.py status --ready-only filtering."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_HELPER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
_HELPER_SPEC = importlib.util.spec_from_file_location("_sibling_loader", _HELPER_PATH)
assert _HELPER_SPEC is not None and _HELPER_SPEC.loader is not None
_HELPER_MOD = sys.modules.get("_sibling_loader")
if _HELPER_MOD is None:
    _HELPER_MOD = importlib.util.module_from_spec(_HELPER_SPEC)
    sys.modules["_sibling_loader"] = _HELPER_MOD
    _HELPER_SPEC.loader.exec_module(_HELPER_MOD)

merge_train = _HELPER_MOD.load_sibling_module("merge_train", cache_name="merge_train_ready_only_mod")


def _make_fake_ta(
    *,
    rollup_results: dict[str, tuple[bool, str]] | None = None,
    prs: list[dict[str, Any]] | None = None,
    eval_by_pr: dict[int, dict[str, Any]] | None = None,
) -> SimpleNamespace:
    results = rollup_results or {}

    def _check_rollup_entry(item: dict[str, Any]) -> tuple[bool, str]:
        name = str(item.get("name") or item.get("context") or "")
        if name in results:
            return results[name]
        conclusion = str(item.get("conclusion") or item.get("state") or "").upper()
        status = str(item.get("status") or "").upper()
        if status and status != "COMPLETED":
            return False, f"pending:{name}"
        if conclusion in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
            return True, ""
        return False, f"failed:{name}"

    class _FakeDecision:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def to_dict(self) -> dict[str, Any]:
            return dict(self._payload)

    class _FakeEngine:
        def __init__(self, **_kwargs: Any) -> None:
            self.kwargs = _kwargs

        def fetch_candidate_prs(self) -> list[dict[str, Any]]:
            return list(prs or [])

        def compute_overlap_matrix(self, _prs: list[dict[str, Any]]) -> dict[int, list[int]]:
            return {}

        def evaluate_pr(self, pr: dict[str, Any], overlapping_prs: list[int] | None = None) -> _FakeDecision:
            del overlapping_prs
            num = int(pr["number"])
            payload = (eval_by_pr or {}).get(num, pr)
            return _FakeDecision(payload)

    return SimpleNamespace(
        _check_rollup_entry=_check_rollup_entry,
        AutopilotEngine=_FakeEngine,
    )


def test_filter_queue_entries_default_returns_all_unchanged() -> None:
    entries = [
        {"number": 1, "mergeable": "MERGEABLE", "ready": True},
        {"number": 2, "mergeable": "CONFLICTING", "ready": False},
        {"number": 3, "mergeable": "UNKNOWN"},
    ]
    filtered = merge_train.filter_queue_entries(entries)
    assert filtered == entries
    assert filtered is not entries


def test_filter_queue_entries_ready_only_filters_properly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(merge_train, "_load_train_autopilot", lambda: _make_fake_ta())

    entries = [
        {"number": 10, "mergeable": "MERGEABLE", "ready": True},
        {"number": 11, "mergeable": "mergeable", "ready": True},
        {
            "number": 12,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [
                {"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"name": "lint", "status": "COMPLETED", "conclusion": "SKIPPED"},
            ],
        },
        {"number": 20, "mergeable": "CONFLICTING", "ready": True},
        {"number": 21, "mergeable": "UNKNOWN", "ready": True},
        {"number": 22, "mergeable": "MERGEABLE", "ready": False},
        {
            "number": 23,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [
                {"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE"},
            ],
        },
        {
            "number": 24,
            "mergeable": "MERGEABLE",
            "statusCheckRollup": [
                {"name": "unit", "status": "IN_PROGRESS", "conclusion": ""},
            ],
        },
        {"number": 25, "mergeable": "MERGEABLE", "statusCheckRollup": []},
        {"number": 26, "mergeable": "MERGEABLE"},
    ]

    filtered = merge_train.filter_queue_entries(entries, ready_only=True)
    assert [e["number"] for e in filtered] == [10, 11, 12]


def test_format_queue_status_empty_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(merge_train, "_load_train_autopilot", lambda: _make_fake_ta())
    assert merge_train._format_queue_status([]) == "merge_train status: no open PRs"
    assert merge_train._format_queue_status([], ready_only=True) == "merge_train status: no ready PRs"
    not_ready = [{"number": 1, "mergeable": "CONFLICTING", "ready": False}]
    assert merge_train._format_queue_status(not_ready, ready_only=True) == "merge_train status: no ready PRs"


def test_format_queue_status_entries_and_reasons(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(merge_train, "_load_train_autopilot", lambda: _make_fake_ta())
    entries = [
        {"number": 101, "mergeable": "MERGEABLE", "ready": True, "head_sha": "abcdef123456"},
        {
            "number": 102,
            "mergeable": "CONFLICTING",
            "ready": False,
            "headRefOid": "9876543210ff",
            "reasons": ["conflict", "ci_red"],
        },
    ]

    full = merge_train._format_queue_status(entries, ready_only=False)
    assert full == (
        "#101 MERGEABLE ready=True sha=abcdef12\n"
        "#102 CONFLICTING ready=False sha=98765432 reasons=conflict,ci_red"
    )

    ready_only = merge_train._format_queue_status(entries, ready_only=True)
    assert ready_only == "#101 MERGEABLE ready=True sha=abcdef12"


def test_build_parser_status_ready_only_flag() -> None:
    parser = merge_train.build_parser()
    args_default = parser.parse_args(["status"])
    assert args_default.command == "status"
    assert args_default.ready_only is False

    args_ready = parser.parse_args(["status", "--ready-only", "--json"])
    assert args_ready.command == "status"
    assert args_ready.ready_only is True
    assert args_ready.json is True


def test_main_status_cli_default_and_ready_only_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prs = [{"number": 1}, {"number": 2}]
    eval_by_pr = {
        1: {"number": 1, "mergeable": "MERGEABLE", "ready": True, "head_sha": "111122223333"},
        2: {"number": 2, "mergeable": "CONFLICTING", "ready": False, "head_sha": "444455556666", "reasons": ["conflict"]},
    }
    monkeypatch.setattr(
        merge_train,
        "_load_train_autopilot",
        lambda: _make_fake_ta(prs=prs, eval_by_pr=eval_by_pr),
    )

    rc = merge_train.main(["status"])
    assert rc == 0
    out_default = capsys.readouterr().out.strip()
    assert "#1 MERGEABLE ready=True sha=11112222" in out_default
    assert "#2 CONFLICTING ready=False sha=44445555 reasons=conflict" in out_default

    rc = merge_train.main(["status", "--ready-only"])
    assert rc == 0
    out_ready = capsys.readouterr().out.strip()
    assert out_ready == "#1 MERGEABLE ready=True sha=11112222"

    rc = merge_train.main(["status", "--ready-only", "--json"])
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert [e["number"] for e in parsed] == [1]
