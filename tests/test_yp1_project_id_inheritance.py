"""Behavioral tests for YP-1 (#7639): fast_spawn project_id inheritance in linked worktrees."""
from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.bus.fast_spawn import (
    _extract_project_id_from_parent_card,
    _resolve_fast_spawn_project_id,
    _resolve_main_repo_root,
)


def _make_linked_worktree(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """Create a synthetic main repo and linked worktree under ``tmp_path``."""
    main_repo = tmp_path / "main-repo"
    main_git = main_repo / ".git"
    wt_git_dir = main_git / "worktrees" / "yp1-wt"
    wt_root = tmp_path / "worktrees" / "yp1-wt"

    wt_git_dir.mkdir(parents=True, exist_ok=True)
    wt_root.mkdir(parents=True, exist_ok=True)
    (wt_git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (wt_root / ".git").write_text(f"gitdir: {wt_git_dir}\n", encoding="utf-8")
    return main_repo, wt_root


def _write_shift_card(
    repo_root: pathlib.Path,
    cid: str,
    payload: dict[str, Any],
    *,
    archived: bool = False,
) -> pathlib.Path:
    bucket = "archive" if archived else "active"
    target_dir = repo_root / ".ops" / "shifts" / bucket
    target_dir.mkdir(parents=True, exist_ok=True)
    card_path = target_dir / f"{cid}.json"
    card_path.write_text(json.dumps(payload), encoding="utf-8")
    return card_path


def _write_repo_config(repo_root: pathlib.Path, payload: dict[str, Any]) -> pathlib.Path:
    cfg_dir = repo_root / ".ops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "fractalpus.json"
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")
    return cfg_path


def test_resolve_main_repo_root_for_linked_worktree(tmp_path: pathlib.Path) -> None:
    main_repo, wt_root = _make_linked_worktree(tmp_path)
    assert _resolve_main_repo_root(wt_root) == main_repo.resolve()
    assert _resolve_main_repo_root(main_repo) is None


def test_linked_worktree_inherits_parent_card_from_main_repo_active_and_archive(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    main_repo, wt_root = _make_linked_worktree(tmp_path)

    active_parent = "11111111-1111-4111-8111-111111111111"
    archived_parent = "22222222-2222-4222-8222-222222222222"
    _write_shift_card(main_repo, active_parent, {"project_id": "proj-main-active"})
    _write_shift_card(main_repo, archived_parent, {"projectId": "proj-main-archive"}, archived=True)

    assert (
        _resolve_fast_spawn_project_id("", repo_root=wt_root, parent_cid=active_parent)
        == "proj-main-active"
    )
    assert (
        _resolve_fast_spawn_project_id("", repo_root=wt_root, parent_cid=archived_parent)
        == "proj-main-archive"
    )


def test_extract_project_id_from_nested_metadata_and_parent_chain_cycle_safe(
    tmp_path: pathlib.Path,
) -> None:
    main_repo, wt_root = _make_linked_worktree(tmp_path)

    nested_parent = "33333333-3333-4333-8333-333333333333"
    _write_shift_card(
        main_repo,
        nested_parent,
        {
            "project_id": "outside-of-project",
            "meta": {"routing": {"antigravity_project_id": "proj-nested-routing"}},
        },
    )
    assert (
        _extract_project_id_from_parent_card(nested_parent, repo_root=wt_root)
        == "proj-nested-routing"
    )

    grandparent = "44444444-4444-4444-8444-444444444444"
    child_parent = "55555555-5555-4555-8555-555555555555"
    _write_shift_card(
        main_repo,
        child_parent,
        {"project_id": "", "parent": {"parent_cid": grandparent}},
    )
    _write_shift_card(
        main_repo,
        grandparent,
        {"context": {"project_id": "proj-grandparent"}, "parent_cid": child_parent},
    )
    assert (
        _extract_project_id_from_parent_card(child_parent, repo_root=wt_root)
        == "proj-grandparent"
    )

    # Cycle with no valid project_id terminates cleanly
    cyc_a = "66666666-6666-4666-8666-666666666666"
    cyc_b = "77777777-7777-4777-8777-777777777777"
    _write_shift_card(main_repo, cyc_a, {"project_id": "outside-of-project", "parent_cid": cyc_b})
    _write_shift_card(main_repo, cyc_b, {"project_id": "", "parent_cid": cyc_a})
    assert _extract_project_id_from_parent_card(cyc_a, repo_root=wt_root) == ""


def test_outside_of_project_sentinel_rejected_across_all_sources(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main_repo, wt_root = _make_linked_worktree(tmp_path)
    parent_cid = "88888888-8888-4888-8888-888888888888"
    _write_shift_card(main_repo, parent_cid, {"project_id": "proj-real-parent"})
    _write_repo_config(main_repo, {"antigravity_project_id": "Outside-Of-Project"})
    monkeypatch.setenv("ANTIGRAVITY_PROJECT_ID", "outside-of-project")

    fake_ob = SimpleNamespace(resolve_project_id=lambda *_a, **_kw: "OUTSIDE-OF-PROJECT")

    assert (
        _resolve_fast_spawn_project_id(
            "outside-of-project",
            ob=fake_ob,
            repo_root=wt_root,
            parent_cid=parent_cid,
            manifest={"project_id": "Outside-Of-Project"},
        )
        == "proj-real-parent"
    )

    # Without a parent card, all sentinel sources collapse to empty string
    assert (
        _resolve_fast_spawn_project_id(
            "outside-of-project",
            ob=fake_ob,
            repo_root=wt_root,
            manifest={"project_id": "Outside-Of-Project"},
        )
        == ""
    )


def test_linked_worktree_falls_back_to_main_repo_config_and_ob_resolver(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    main_repo, wt_root = _make_linked_worktree(tmp_path)
    _write_repo_config(main_repo, {"antigravity_project_id": "proj-main-config"})

    assert _resolve_fast_spawn_project_id("", repo_root=wt_root) == "proj-main-config"

    seen_cwds: list[pathlib.Path | None] = []

    def _fake_resolve(_raw: str, *, manifest: Any = None, cwd: pathlib.Path | None = None) -> str:
        seen_cwds.append(cwd)
        if cwd is not None and cwd.resolve() == main_repo.resolve():
            return "proj-ob-main"
        return "outside-of-project"

    fake_ob = SimpleNamespace(resolve_project_id=_fake_resolve)
    assert _resolve_fast_spawn_project_id("", ob=fake_ob, repo_root=wt_root) == "proj-ob-main"
    assert main_repo.resolve() in {p.resolve() for p in seen_cwds if p is not None}
