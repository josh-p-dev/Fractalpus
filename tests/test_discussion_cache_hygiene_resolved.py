"""Behavioral regression tests for discussion cache hygiene on RESOLVED/closed items (#6969)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.feedback import (
    discussion_closeout_hook,
    discussion_sync,
    intake_dispatcher,
)
from fractalpus.security.prompt_injection_firewall import TRUST_TIER_SOLE_FOUNDER


def _write_card(
    repo_root: Path,
    discussion_number: int,
    *,
    title: str = "Founder feedback",
    closed: bool = False,
    resolved: bool = False,
    triaged: bool = False,
    state: str = "OPEN",
    state_reason: str = "",
) -> Path:
    intake_dir = repo_root / intake_dispatcher.INTAKE_DIR_RELPATH
    intake_dir.mkdir(parents=True, exist_ok=True)
    card_path = intake_dir / f"discussion_{discussion_number}.json"
    payload: dict[str, Any] = {
        "discussion_number": discussion_number,
        "discussion_id": f"D_{discussion_number}",
        "full_title": title,
        "trust_tier": TRUST_TIER_SOLE_FOUNDER,
        "closed": closed,
        "resolved": resolved,
        "triaged": triaged,
        "state": state,
        "state_reason": state_reason,
        "updated_at": "2026-12-31T00:00:00Z",
    }
    card_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return card_path


def _write_state(repo_root: Path, numbers: list[int]) -> Path:
    state_path = repo_root / intake_dispatcher.DISPATCH_STATE_RELPATH
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": intake_dispatcher.SCHEMA_VERSION,
        "dispatched_numbers": {
            str(n): {"discussion_number": n, "updated_at": "2026-12-31T00:00:00Z"}
            for n in numbers
        },
        "updated_utc": "2026-12-31T00:00:00Z",
    }
    state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return state_path


def test_find_untriaged_excludes_resolved_and_closed_states(tmp_path: Path) -> None:
    _write_card(tmp_path, 101, title="Still open")
    _write_card(tmp_path, 102, title="Closed flag", closed=True)
    _write_card(tmp_path, 103, title="Resolved flag", resolved=True)
    _write_card(tmp_path, 104, title="State CLOSED", state="CLOSED")
    _write_card(tmp_path, 105, title="State RESOLVED", state="RESOLVED")
    _write_card(tmp_path, 106, title="Reason RESOLVED", state="OPEN", state_reason="RESOLVED")
    _write_card(tmp_path, 107, title="Reason DUPLICATE", state="OPEN", state_reason="DUPLICATE")

    found = intake_dispatcher.find_untriaged_founder_discussions(tmp_path)
    assert [c["discussion_number"] for c in found] == [101]

    banner = intake_dispatcher.format_untriaged_banner(tmp_path)
    assert "#101" in banner
    for hidden in ("#102", "#103", "#104", "#105", "#106", "#107"):
        assert hidden not in banner


def test_prune_resolved_from_cache_updates_cards_and_state_atomically(tmp_path: Path) -> None:
    open_card = _write_card(tmp_path, 201, title="Keep open")
    target_card = _write_card(tmp_path, 202, title="Mark resolved")
    state_path = _write_state(tmp_path, [201, 202])

    res = intake_dispatcher.prune_resolved_from_cache(
        tmp_path,
        discussion_numbers=[202],
        reason="RESOLVED",
    )
    assert res["ok"] is True
    assert res["pruned_cards"] == [202]
    assert res["pruned_state_keys"] == ["202"]

    open_data = json.loads(open_card.read_text(encoding="utf-8"))
    target_data = json.loads(target_card.read_text(encoding="utf-8"))
    assert open_data["closed"] is False
    assert target_data["closed"] is True
    assert target_data["resolved"] is True
    assert target_data["triaged"] is True
    assert target_data["state"] == "CLOSED"
    assert target_data["state_reason"] == "RESOLVED"

    state_data = json.loads(state_path.read_text(encoding="utf-8"))
    assert "201" in state_data["dispatched_numbers"]
    assert "202" not in state_data["dispatched_numbers"]

    found = intake_dispatcher.find_untriaged_founder_discussions(tmp_path)
    assert [c["discussion_number"] for c in found] == [201]


def test_prune_resolved_from_cache_remove_cards_and_dry_run(tmp_path: Path) -> None:
    card_path = _write_card(tmp_path, 301, title="Already resolved", state_reason="RESOLVED")
    state_path = _write_state(tmp_path, [301])

    dry = intake_dispatcher.prune_resolved_from_cache(tmp_path, dry_run=True, remove_cards=True)
    assert dry["dry_run"] is True
    assert dry["pruned_cards"] == [301]
    assert card_path.is_file()
    assert "301" in json.loads(state_path.read_text(encoding="utf-8"))["dispatched_numbers"]

    real = intake_dispatcher.prune_resolved_from_cache(tmp_path, remove_cards=True)
    assert real["pruned_cards"] == [301]
    assert not card_path.is_file()
    assert "301" not in json.loads(state_path.read_text(encoding="utf-8"))["dispatched_numbers"]


def test_release_closeout_prunes_resolved_discussion_from_cache(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    _write_card(tmp_path, 401, title="Release closeout target")
    _write_state(tmp_path, [401])

    monkeypatch.setattr(
        discussion_closeout_hook,
        "find_linked_issues_for_discussion",
        lambda *_a, **_kw: [{"number": 99, "state": "CLOSED"}],
    )
    monkeypatch.setattr(
        discussion_closeout_hook.discussion_sync,
        "post_discussion_comment",
        lambda **_kw: {"ok": True},
    )
    monkeypatch.setattr(
        discussion_closeout_hook,
        "_call_optional_sync_helper",
        lambda _name, **_kw: {"ok": True},
    )

    out = discussion_closeout_hook.handle_release_closeout_discussion(
        repo_root=tmp_path,
        repo_slug="josh-p-dev/Fractalpus",
        discussion_number=401,
        release_tag="v9.9.9",
    )
    assert out["auto_closed"] is True
    assert out["cache_pruned"]["pruned_cards"] == [401]
    assert intake_dispatcher.find_untriaged_founder_discussions(tmp_path) == []
    assert intake_dispatcher.format_untriaged_banner(tmp_path) == ""


def test_reconcile_cached_discussions_prunes_closed_and_keeps_open(tmp_path: Path) -> None:
    _write_card(tmp_path, 5758, title="Resolved 5758")
    _write_card(tmp_path, 5999, title="Resolved 5999")
    _write_card(tmp_path, 6005, title="Resolved 6005")
    _write_card(tmp_path, 6010, title="Still open 6010")
    _write_state(tmp_path, [5758, 5999, 6005, 6010])

    seen: list[int] = []

    def _fetcher(candidates: list[int]) -> dict[int, Any]:
        seen.extend(candidates)
        return {
            5758: True,
            5999: "CLOSED",
            6005: {"closed": True, "state": "CLOSED"},
            6010: {"closed": False, "state": "OPEN"},
        }

    res = intake_dispatcher.reconcile_cached_discussions(
        tmp_path,
        github_state_fetcher=_fetcher,
    )
    assert res["ok"] is True
    assert res["offline"] is False
    assert seen == [5758, 5999, 6005, 6010]
    assert res["pruned_cards"] == [5758, 5999, 6005]
    assert res["pruned_state_keys"] == ["5758", "5999", "6005"]
    found = intake_dispatcher.find_untriaged_founder_discussions(tmp_path)
    assert [c["discussion_number"] for c in found] == [6010]


def test_reconcile_cached_discussions_offline_and_open_numbers(tmp_path: Path) -> None:
    _write_card(tmp_path, 5758, title="Cached 5758")
    _write_card(tmp_path, 5999, title="Cached 5999")
    _write_card(tmp_path, 6005, title="Cached 6005")
    _write_card(tmp_path, 6010, title="Open 6010")

    def _boom(_candidates: list[int]) -> dict[int, Any]:
        raise RuntimeError("offline")

    offline_res = intake_dispatcher.reconcile_cached_discussions(
        tmp_path,
        github_state_fetcher=_boom,
    )
    assert offline_res["ok"] is True
    assert offline_res["offline"] is True
    assert offline_res["pruned_cards"] == []
    assert [
        c["discussion_number"]
        for c in intake_dispatcher.find_untriaged_founder_discussions(tmp_path)
    ] == [5758, 5999, 6005, 6010]

    open_res = intake_dispatcher.reconcile_cached_discussions(
        tmp_path,
        open_numbers=[6010],
    )
    assert open_res["ok"] is True
    assert open_res["offline"] is False
    assert open_res["pruned_cards"] == [5758, 5999, 6005]
    assert [
        c["discussion_number"]
        for c in intake_dispatcher.find_untriaged_founder_discussions(tmp_path)
    ] == [6010]


def test_sync_discussions_reconciles_stale_cached_cards(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    _write_card(tmp_path, 5758, title="Stale 5758")
    _write_card(tmp_path, 5999, title="Stale 5999")
    _write_card(tmp_path, 6005, title="Stale 6005")
    _write_card(tmp_path, 6010, title="Open 6010")
    _write_state(tmp_path, [5758, 5999, 6005, 6010])

    remote_by_number: dict[int, dict[str, Any]] = {
        5758: {"number": 5758, "closed": True, "state": "CLOSED"},
        5999: {"number": 5999, "closed": True, "state": "CLOSED"},
        6005: {"number": 6005, "closed": True, "state": "CLOSED"},
    }
    monkeypatch.setattr(
        discussion_sync,
        "fetch_discussion_by_number",
        lambda _slug, num, runner=None: remote_by_number.get(num),
    )

    out = discussion_sync.sync_discussions(
        repo_root=tmp_path,
        repo_slug="josh-p-dev/Fractalpus",
        discussions=[
            {
                "id": "D_6010",
                "number": 6010,
                "title": "Open 6010",
                "closed": False,
                "author": {"login": "josh-p-dev"},
                "authorAssociation": "OWNER",
            }
        ],
        auto_comment_intake=False,
    )
    assert out["ok"] is True
    assert out["reconciliation"]["pruned_cards"] == [5758, 5999, 6005]
    assert [
        c["discussion_number"]
        for c in intake_dispatcher.find_untriaged_founder_discussions(tmp_path)
    ] == [6010]
