"""Adversarial falsification tests for BU-1 (#8253) launch open-state & living-spec gate."""

from __future__ import annotations

import json
import pathlib
import time
from typing import Any
from unittest.mock import MagicMock

import pytest

from fractalpus.bus_cells import budget_circuit_cell as bcc
from fractalpus.bus_cells._shared import BusUserError


def _write_cached_issue(
    repo_root: pathlib.Path,
    repo: str,
    issue_num: str,
    issue_data: dict[str, Any],
) -> pathlib.Path:
    cache_dir = repo_root / ".ops" / "github_living_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    slug = repo.replace("/", "__")
    path = cache_dir / f"{slug}_issue_{issue_num}.json"
    path.write_text(
        json.dumps({"cached_at": time.time(), "repo": repo, "issue": issue_data}),
        encoding="utf-8",
    )
    return path


def _patch_github_cfg(monkeypatch: pytest.MonkeyPatch, repo: str = "josh-p-dev/Fractalpus") -> None:
    fake_cfg = MagicMock()
    fake_cfg.resolve_github.return_value = {"repo": repo, "enforce_issue_binding": True}
    monkeypatch.setattr(bcc, "config_loader", fake_cfg)
    monkeypatch.setattr(bcc, "_emit_cell_decision_effect", lambda **_: None)


def test_launch_rejects_closed_bound_issue(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_github_cfg(monkeypatch)
    _write_cached_issue(
        tmp_path,
        "josh-p-dev/Fractalpus",
        "8253",
        {
            "number": 8253,
            "state": "CLOSED",
            "title": "Valid title for closed issue",
            "body": "## Context\nDetailed context.\n## Acceptance Criteria\n- Something works.",
            "labels": [],
        },
    )
    with pytest.raises(BusUserError, match=r"CLOSED"):
        bcc._enforce_gh_issue_binding(
            slot="l2_bu1",
            level="L2",
            epic_issue="8250",
            ticket_issue="8253",
            cwd=tmp_path,
        )


def test_launch_rejects_hollow_open_issue_with_enrich_hint(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_github_cfg(monkeypatch)
    _write_cached_issue(
        tmp_path,
        "josh-p-dev/Fractalpus",
        "8253",
        {
            "number": 8253,
            "state": "OPEN",
            "title": "Fix bug",
            "body": "pytest passes",
            "labels": [],
        },
    )
    with pytest.raises(BusUserError) as exc_info:
        bcc._enforce_gh_issue_binding(
            slot="l2_bu1",
            level="L2",
            epic_issue="8250",
            ticket_issue="8253",
            cwd=tmp_path,
        )
    err = exc_info.value
    assert "fractalpus board enrich --issue 8253" in (getattr(err, "hint", "") or str(err))


def test_l3_inheriting_valid_parent_skips_duplicate_semantic_check(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_github_cfg(monkeypatch)
    _write_cached_issue(
        tmp_path,
        "josh-p-dev/Fractalpus",
        "8250",
        {
            "number": 8250,
            "state": "OPEN",
            "title": "Fix bug",
            "body": "pytest passes",
            "labels": [],
        },
    )
    eval_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        bcc,
        "_evaluate_issue_spec_quality",
        lambda data: (eval_calls.append(data) or (True, [])),
    )
    detail = bcc._enforce_gh_issue_binding(
        slot="l3_bu1",
        level="L3",
        epic_issue="8250",
        ticket_issue="",
        parent_issue="8250",
        cwd=tmp_path,
    )
    assert eval_calls == []
    assert detail is not None
    assert detail["semantic_check_skipped"] is True


def test_hotfix_flag_allows_p0_and_marks_post_incident_enrichment(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_github_cfg(monkeypatch)
    _write_cached_issue(
        tmp_path,
        "josh-p-dev/Fractalpus",
        "9999",
        {
            "number": 9999,
            "state": "OPEN",
            "title": "Fix bug",
            "body": "urgent outage",
            "labels": [{"name": "priority:P0"}],
        },
    )
    detail = bcc._enforce_gh_issue_binding(
        slot="l2_hotfix",
        level="L2",
        epic_issue="8250",
        ticket_issue="9999",
        hotfix=True,
        cwd=tmp_path,
    )
    assert detail is not None
    assert detail["hotfix"] is True
    assert "needs:post-incident-enrichment" in detail["required_labels"]
