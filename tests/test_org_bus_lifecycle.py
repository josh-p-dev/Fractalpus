"""Focused lifecycle tests for Wave 8.5 / Epic F2 (#185)."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import config_loader  # noqa: E402
import org_bus  # noqa: E402
import org_bus_supervisor  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_user_config(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "FRACTALPUS_USER_CONFIG",
        str(tmp_path / "nonexistent_user_config.json"),
    )


def test_bus_status_never_hangs_with_many_unreachable_cards(tmp_path, monkeypatch, capsys):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    for i in range(60):
        card = {
            "conversation_id": f"cid-{i:04d}",
            "slot": f"l2_test_{i:04d}",
            "level": "L2",
            "role": "builder",
            "done_sentinel": str(tmp_path / f"missing_{i}.json"),
        }
        (shifts_dir / f"card-{i:04d}.json").write_text(json.dumps(card), encoding="utf-8")

    def fake_slow_call_cs(method, payload, timeout=None):
        time.sleep(0.15)
        raise RuntimeError("unreachable")

    monkeypatch.setattr(org_bus, "call_cs", fake_slow_call_cs)
    monkeypatch.setenv("FRACTALPUS_STATUS_TIMEOUT_S", "1.0")

    args = argparse.Namespace(
        manifest="",
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        include_retired=False,
        all=False,
        max_age_hours=24.0,
        tree=False,
        json=True,
        ascii=False,
    )
    t0 = time.monotonic()
    rc = org_bus.cmd_status(args)
    elapsed = time.monotonic() - t0

    assert rc == 0
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed < 3.0, f"cmd_status took too long: {elapsed:.2f}s"
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) >= 1
    assert rows[0]["run_state"].startswith("ERR(")
    assert rows[-1]["run_state"] == "UNKNOWN"


def test_notify_and_maybe_retire_on_terminal_done_no_children(tmp_path):
    sent = []
    retired = []
    done_path = tmp_path / "DONE.json"
    done_data = {
        "status": "completed",
        "summary": "All lifecycle fixes verified.",
        "parent_conversation_id": "parent-1",
    }
    res = org_bus_supervisor.notify_and_maybe_retire_on_done(
        cid="child-1",
        slot="l2_f2",
        done_data=done_data,
        done_path=done_path,
        send_fn=lambda p, m: sent.append((p, m)),
        active_children_fn=lambda c: [],
        retire_fn=lambda c, archive=False: retired.append((c, archive)),
    )
    assert res["notified_parent"] is True
    assert res["retired"] is True
    assert len(sent) == 1
    assert sent[0][0] == "parent-1"
    assert "[DONE]" in sent[0][1]
    assert "completed" in sent[0][1]
    assert str(done_path) in sent[0][1]
    assert retired == [("child-1", True)]


def test_notify_and_maybe_retire_skips_retire_with_live_children(tmp_path):
    sent = []
    retired = []
    res = org_bus_supervisor.notify_and_maybe_retire_on_done(
        cid="child-2",
        slot="l1_f",
        done_data={"status": "failed", "summary": "Blocked", "parent_conversation_id": "l0-root"},
        done_path=tmp_path / "DONE.json",
        send_fn=lambda p, m: sent.append((p, m)),
        active_children_fn=lambda c: ["grandchild-9"],
        retire_fn=lambda c, archive=False: retired.append((c, archive)),
    )
    assert res["notified_parent"] is True
    assert res["retired"] is False
    assert res["active_children"] == ["grandchild-9"]
    assert retired == []


def test_notify_and_maybe_retire_ignores_non_terminal_status(tmp_path):
    sent = []
    retired = []
    res = org_bus_supervisor.notify_and_maybe_retire_on_done(
        cid="child-3",
        slot="l2_f3",
        done_data={"status": "in_progress", "summary": "Working", "parent_conversation_id": "p"},
        done_path=tmp_path / "DONE.json",
        send_fn=lambda p, m: sent.append((p, m)),
        active_children_fn=lambda c: [],
        retire_fn=lambda c, archive=False: retired.append((c, archive)),
    )
    assert res["notified_parent"] is False
    assert res["retired"] is False
    assert sent == []
    assert retired == []


def test_idle_stall_alert_formatting_and_event():
    evt = org_bus_supervisor.evaluate_stall_idle(
        "l2_quiet",
        "cid-quiet",
        conv_state="IDLE",
        last_progress_ts=100.0,
        now_ts=450.0,
        stall_seconds=300.0,
        liveness={"busy": False},
    )
    assert evt is not None
    assert evt["event"] == org_bus_supervisor.EVENT_STALL_IDLE
    alert = org_bus_supervisor.format_idle_stall_alert("l2_quiet", "cid-quiet", 350.0, 300.0)
    assert "[IDLE-STALL]" in alert
    assert "l2_quiet" in alert
    assert "cid-quiet" in alert


def test_version_bump_matches_2_0_1():
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    plugin = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    version = plugin["version"]
    assert f'version = "{version}"' in pyproject
    assert f"## [{version}]" in changelog


def test_no_founder_wording_in_org_bus():
    legacy_term = "f" + "ounder"
    src = (SCRIPTS_DIR / "org_bus.py").read_text(encoding="utf-8")
    assert legacy_term not in src.lower()


# ---------------------------------------------------------------------------
# P0 Fix 1 — Shift-successor cascade protection in retire_conversation_tree
# ---------------------------------------------------------------------------


def _write_card(shifts_dir: pathlib.Path, cid: str, **extra) -> pathlib.Path:
    card = {"conversation_id": cid, "status": "active", "active": True}
    card.update(extra)
    path = shifts_dir / f"{cid}.json"
    path.write_text(json.dumps(card), encoding="utf-8")
    return path


def _make_fake_cs():
    calls = []

    def fake_cs(method, payload, timeout=None):
        calls.append((method, payload))
        if method == "GetConversation":
            cid = payload.get("conversationId", "")
            return {
                "conversation": {
                    "id": cid,
                    "title": f"Shift {cid}",
                    "summary": f"Summary {cid}",
                    "tags": ["l0"],
                    "pinned": True,
                    "archived": False,
                }
            }
        return {"ok": True}

    return calls, fake_cs


def _updated_cids(calls):
    return [p.get("conversationId") for m, p in calls if m == "UpdateConversation"]


def test_retire_tree_l0_cascade_blocks_l0_new_and_rebound_l1(tmp_path):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    _write_card(shifts_dir, "l0-old", level="L0")
    p_l0_new = _write_card(shifts_dir, "l0-new", pcp_level="l0", parent_conversation_id="l0-old")
    p_l1_rebound = _write_card(shifts_dir, "l1-rebound", level="L1", parent_conversation_id="l0-new")
    p_l1_old = _write_card(shifts_dir, "l1-old-child", level="L1", parent_conversation_id="l0-old")

    calls, fake_cs = _make_fake_cs()
    res = org_bus_supervisor.retire_conversation_tree(
        "l0-old",
        shifts_dir=str(shifts_dir),
        call_cs_fn=fake_cs,
        recursive=True,
    )

    assert res["skipped_shift_successors"] == ["l0-new"]
    updated = set(_updated_cids(calls))
    assert "l0-old" in updated
    assert "l1-old-child" in updated
    assert "l0-new" not in updated
    assert "l1-rebound" not in updated

    assert json.loads(p_l1_old.read_text(encoding="utf-8")).get("retired") is True
    for untouched in (p_l0_new, p_l1_rebound):
        data = json.loads(untouched.read_text(encoding="utf-8"))
        assert not data.get("retired")
        assert not data.get("archived")


def test_retire_tree_l0_only_when_no_old_children(tmp_path):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    _write_card(shifts_dir, "l0-old", level="L0")
    p_l0_new = _write_card(shifts_dir, "l0-new", pcp_level="l0", parent_conversation_id="l0-old")
    p_l1_rebound = _write_card(shifts_dir, "l1-rebound", level="L1", parent_conversation_id="l0-new")

    calls, fake_cs = _make_fake_cs()
    res = org_bus_supervisor.retire_conversation_tree(
        "l0-old",
        shifts_dir=str(shifts_dir),
        call_cs_fn=fake_cs,
        recursive=True,
    )

    assert res["skipped_shift_successors"] == ["l0-new"]
    assert _updated_cids(calls) == ["l0-old"]
    for untouched in (p_l0_new, p_l1_rebound):
        data = json.loads(untouched.read_text(encoding="utf-8"))
        assert not data.get("retired")
        assert not data.get("archived")


def test_retire_tree_recursive_false_omits_empty_skipped_key(tmp_path):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    _write_card(shifts_dir, "l0-old", level="L0")
    _write_card(shifts_dir, "l0-new", pcp_level="l0", parent_conversation_id="l0-old")

    calls, fake_cs = _make_fake_cs()
    res = org_bus_supervisor.retire_conversation_tree(
        "l0-old",
        shifts_dir=str(shifts_dir),
        call_cs_fn=fake_cs,
        recursive=False,
    )

    assert "skipped_shift_successors" not in res
    assert set(res.keys()) == {"retired", "new_title", "archived", "cards_updated", "retired_utc"}
    assert _updated_cids(calls) == ["l0-old"]


def test_retire_tree_same_level_l1_successor_protection(tmp_path):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    _write_card(shifts_dir, "l1-old", level="L1")
    p_l2_direct = _write_card(shifts_dir, "l2-direct", level="L2", parent_conversation_id="l1-old")
    p_l1_new = _write_card(shifts_dir, "l1-new", level="l1", parent_conversation_id="l1-old")
    p_l2_under_new = _write_card(shifts_dir, "l2-under-new", level="L2", parent_conversation_id="l1-new")

    calls, fake_cs = _make_fake_cs()
    res = org_bus_supervisor.retire_conversation_tree(
        "l1-old",
        shifts_dir=str(shifts_dir),
        call_cs_fn=fake_cs,
        recursive=True,
    )

    assert res["skipped_shift_successors"] == ["l1-new"]
    updated = set(_updated_cids(calls))
    assert "l1-old" in updated
    assert "l2-direct" in updated
    assert "l1-new" not in updated
    assert "l2-under-new" not in updated

    assert json.loads(p_l2_direct.read_text(encoding="utf-8")).get("retired") is True
    for untouched in (p_l1_new, p_l2_under_new):
        data = json.loads(untouched.read_text(encoding="utf-8"))
        assert not data.get("retired")
        assert not data.get("archived")


def test_retire_tree_child_without_level_not_treated_as_l0(tmp_path):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    _write_card(shifts_dir, "l0-old", level="L0")
    p_unleveled = _write_card(shifts_dir, "child-no-level", parent_conversation_id="l0-old")

    calls, fake_cs = _make_fake_cs()
    res = org_bus_supervisor.retire_conversation_tree(
        "l0-old",
        shifts_dir=str(shifts_dir),
        call_cs_fn=fake_cs,
        recursive=True,
    )

    assert "skipped_shift_successors" not in res
    updated = set(_updated_cids(calls))
    assert "l0-old" in updated
    assert "child-no-level" in updated
    assert json.loads(p_unleveled.read_text(encoding="utf-8")).get("retired") is True


# ---------------------------------------------------------------------------
# P0 Fix 2 — cmd_rotate_shift auto-severs parent_conversation_id on L0 rotation
# ---------------------------------------------------------------------------


def _run_rotate_case(tmp_path, monkeypatch, role_level, old_parent, new_parent, create_new_card=True):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    current_md = ops_dir / "CURRENT.md"
    current_md.write_text("# Current\n", encoding="utf-8")
    handoff_out = ops_dir / "SHIFT_HANDOFF.md"
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir(parents=True, exist_ok=True)

    old_cid = "old-cid"
    new_cid = "new-cid"
    old_kwargs = {"level": role_level}
    if old_parent is not None:
        old_kwargs["parent_conversation_id"] = old_parent
    _write_card(shifts_dir, old_cid, **old_kwargs)

    new_card_path = None
    if create_new_card:
        new_card_path = _write_card(
            shifts_dir,
            new_cid,
            level=role_level,
            parent_conversation_id=new_parent,
        )

    _, fake_cs = _make_fake_cs()
    deps = {"call_cs_fn": fake_cs}
    if hasattr(org_bus_supervisor, "collect_snapshot"):
        deps["collect_snapshot_fn"] = lambda *a, **k: {}

    args = argparse.Namespace(
        shift_id="shift-test",
        role_level=role_level,
        conversation_id=old_cid,
        parent_cid=old_parent or "",
        trigger_level="soft",
        trigger_reason="test rotation",
        intent="test",
        next_move="continue",
        manifest="",
        repo_root=str(tmp_path),
        ops_dir=str(ops_dir),
        current_md=str(current_md),
        handoff_out=str(handoff_out),
        no_retire=True,
        dry_run=False,
        archive=False,
        recursive=False,
        new_conversation_id=new_cid,
        shifts_dir=str(shifts_dir),
        artifact_dir=str(artifact_dir),
    )
    rc = org_bus_supervisor.cmd_rotate_shift(args, **deps)
    assert rc == 0
    return json.loads(new_card_path.read_text(encoding="utf-8")) if new_card_path else None


def test_rotate_shift_l0_severs_empty_parent_to_human(tmp_path, monkeypatch):
    new_card = _run_rotate_case(tmp_path, monkeypatch, "L0", None, "old-cid")
    assert new_card["parent_conversation_id"] == "human"


def test_rotate_shift_l0_severs_self_ref_parent_to_human(tmp_path, monkeypatch):
    new_card = _run_rotate_case(tmp_path, monkeypatch, "L0", "old-cid", "old-cid")
    assert new_card["parent_conversation_id"] == "human"


def test_rotate_shift_l0_preserves_prev_owner_parent(tmp_path, monkeypatch):
    new_card = _run_rotate_case(tmp_path, monkeypatch, "L0", "prev-owner", "old-cid")
    assert new_card["parent_conversation_id"] == "prev-owner"


def test_rotate_shift_l1_does_not_sever_parent(tmp_path, monkeypatch):
    new_card = _run_rotate_case(tmp_path, monkeypatch, "L1", "l0-root", "old-cid")
    assert new_card["parent_conversation_id"] == "old-cid"


def test_rotate_shift_missing_new_card_does_not_crash(tmp_path, monkeypatch):
    result = _run_rotate_case(tmp_path, monkeypatch, "L0", None, "old-cid", create_new_card=False)
    assert result is None


# ---------------------------------------------------------------------------
# P0 Fix 3 — unretire_conversation_quiet
# ---------------------------------------------------------------------------


def _make_unretire_cs(title, tags, summary="Fallback Summary"):
    calls = []

    def fake_cs(method, payload, timeout=None):
        calls.append((method, payload))
        if method == "GetConversation":
            return {
                "conversation": {
                    "id": payload.get("conversationId", ""),
                    "state": {"summary": summary},
                    "annotations": {
                        "title": title,
                        "tags": list(tags),
                        "pinned": False,
                        "archived": True,
                    },
                }
            }
        return {"ok": True}

    return calls, fake_cs


def test_unretire_strips_repeated_shift_ended_prefix_and_cleans_tags(tmp_path):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    card_path = _write_card(
        shifts_dir,
        "cid-l0",
        level="L0",
        status="retired",
        active=False,
        retired=True,
        retired_utc="2026-12-20T00:00:00Z",
        archived=True,
    )
    calls, fake_cs = _make_unretire_cs(
        "[shift-ended]  [SHIFT-ENDED]   My L0 Shift",
        ["l0", "shift-ended", "active"],
    )

    org_bus_supervisor.unretire_conversation_quiet(
        "cid-l0",
        shifts_dir=str(shifts_dir),
        call_cs_fn=fake_cs,
    )

    updates = [p for m, p in calls if m == "UpdateConversation"]
    assert len(updates) == 1
    ann = updates[0]["annotations"]
    assert ann["title"] == "My L0 Shift"
    assert ann["tags"] == ["l0", "active"]
    assert ann["pinned"] is True
    assert ann["archived"] is False

    card = json.loads(card_path.read_text(encoding="utf-8"))
    assert card.get("retired") is False or "retired" not in card
    assert not card.get("retired_utc")
    assert not card.get("archived")
    assert card["active"] is True
    assert card["status"] == "active"


def test_unretire_empty_title_after_strip_falls_back(tmp_path):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    _write_card(shifts_dir, "cid-empty", level="L1", status="retired", retired=True)
    calls, fake_cs = _make_unretire_cs("[SHIFT-ENDED]   [shift-ended]", ["shift-ended"], summary="Recovered Summary")

    org_bus_supervisor.unretire_conversation_quiet(
        "cid-empty",
        shifts_dir=str(shifts_dir),
        call_cs_fn=fake_cs,
    )

    ann = [p for m, p in calls if m == "UpdateConversation"][0]["annotations"]
    assert ann["title"] == "Recovered Summary"
    assert ann["tags"] == []
    assert ann["pinned"] is True
    assert ann["archived"] is False


def test_unretire_pin_policy_by_level(tmp_path):
    for level, expected_pin in (("L0", True), ("L1", True), ("L2", False), ("L3", False)):
        shifts_dir = tmp_path / f"shifts_{level}"
        shifts_dir.mkdir()
        cid = f"cid-{level.lower()}"
        _write_card(shifts_dir, cid, level=level, status="retired", retired=True, archived=True)
        calls, fake_cs = _make_unretire_cs(f"[SHIFT-ENDED] {level} Shift", ["shift-ended", level.lower()])

        org_bus_supervisor.unretire_conversation_quiet(
            cid,
            shifts_dir=str(shifts_dir),
            call_cs_fn=fake_cs,
        )

        ann = [p for m, p in calls if m == "UpdateConversation"][0]["annotations"]
        assert ann["pinned"] is expected_pin, f"level={level} expected pinned={expected_pin}"
        assert ann["archived"] is False


# ---------------------------------------------------------------------------
# Astra Pass-1 P0/P1/P2 regression tests
# ---------------------------------------------------------------------------


def test_rotate_shift_recursive_protects_unleveled_successor_rebound_child_and_stale_manifest(tmp_path):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    current_md = ops_dir / "CURRENT.md"
    current_md.write_text("# Current\n", encoding="utf-8")
    handoff_out = ops_dir / "SHIFT_HANDOFF.md"
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir(parents=True, exist_ok=True)

    # Stale manifest still claims both successor and rebound child belong to l0-old.
    stale_manifest = ops_dir / "stale_manifest.json"
    stale_manifest.write_text(
        json.dumps(
            {
                "conversations": [
                    {"conversation_id": "l0-old", "level": "L0"},
                    {"conversation_id": "l0-new", "parent_conversation_id": "l0-old"},
                    {"conversation_id": "l1-rebound", "level": "L1", "parent_conversation_id": "l0-old"},
                    {"conversation_id": "l1-old", "level": "L1", "parent_conversation_id": "l0-old"},
                ]
            }
        ),
        encoding="utf-8",
    )

    _write_card(shifts_dir, "l0-old", level="L0", parent_cid="owner-alias")
    # Unleveled successor pointing to l0-old via parent_conversation_id & parent_cid aliases
    p_new = _write_card(shifts_dir, "l0-new", parent_conversation_id="l0-old", parent_cid="l0-old")
    # Rebound child whose card says l0-new (stale manifest still says l0-old)
    p_rebound = _write_card(shifts_dir, "l1-rebound", level="L1", parent_conversation_id="l0-new")
    p_old_child = _write_card(shifts_dir, "l1-old", level="L1", parent_conversation_id="l0-old")

    calls, fake_cs = _make_fake_cs()
    args = argparse.Namespace(
        shift_id="shift-p0",
        role_level="L0",
        conversation_id="l0-old",
        parent_cid="",
        trigger_level="soft",
        trigger_reason="p0 regression",
        intent="test",
        next_move="continue",
        manifest=str(stale_manifest),
        repo_root=str(tmp_path),
        ops_dir=str(ops_dir),
        current_md=str(current_md),
        handoff_out=str(handoff_out),
        no_retire=False,
        dry_run=False,
        archive=True,
        recursive=True,
        new_conversation_id="l0-new",
        shifts_dir=str(shifts_dir),
        artifact_dir=str(artifact_dir),
    )
    rc = org_bus_supervisor.cmd_rotate_shift(args, call_cs_fn=fake_cs)
    assert rc == 0

    new_card = json.loads(p_new.read_text(encoding="utf-8"))
    assert new_card["parent_conversation_id"] == "owner-alias"
    assert new_card["parent_cid"] == "owner-alias"
    assert not new_card.get("retired")
    assert not new_card.get("archived")

    rebound_card = json.loads(p_rebound.read_text(encoding="utf-8"))
    assert not rebound_card.get("retired")
    assert not rebound_card.get("archived")

    old_child_card = json.loads(p_old_child.read_text(encoding="utf-8"))
    assert old_child_card.get("retired") is True

    updates_by_cid = {}
    for method, payload in calls:
        if method == "UpdateConversation":
            updates_by_cid.setdefault(payload.get("conversationId"), []).append(payload.get("annotations") or {})

    assert any(ann.get("archived") is True and "[SHIFT-ENDED]" in str(ann.get("title") or "") for ann in updates_by_cid["l0-old"])
    assert any(ann.get("archived") is True and "[SHIFT-ENDED]" in str(ann.get("title") or "") for ann in updates_by_cid["l1-old"])
    assert "l1-rebound" not in updates_by_cid
    assert updates_by_cid.get("l0-new") == [{"pinned": True, "archived": False}]


def test_rotate_shift_rejects_identical_old_and_new_cid(tmp_path):
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    args = argparse.Namespace(
        shift_id="shift-same",
        role_level="L0",
        conversation_id="same-cid",
        parent_cid="",
        trigger_level="soft",
        trigger_reason="invalid",
        intent="test",
        next_move="continue",
        manifest="",
        repo_root=str(tmp_path),
        ops_dir=str(ops_dir),
        current_md=str(ops_dir / "CURRENT.md"),
        handoff_out=str(ops_dir / "SHIFT_HANDOFF.md"),
        no_retire=False,
        dry_run=False,
        archive=True,
        recursive=True,
        new_conversation_id="same-cid",
        shifts_dir=str(tmp_path / "shifts"),
        artifact_dir=str(tmp_path / "artifacts"),
    )
    with pytest.raises(ValueError, match="distinct"):
        org_bus_supervisor.cmd_rotate_shift(args, call_cs_fn=_make_fake_cs()[1])


def test_discover_descendants_merges_registry_level_before_bfs_and_prefers_card_parent(tmp_path):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    reg_dir = tmp_path / "out_old"
    reg_dir.mkdir()

    # l0-new card has NO level, only parent_conversation_id=l0-old.
    # Its L0 level lives ONLY in a registry discovered under l0-old's output_dir.
    _write_card(shifts_dir, "l0-old", level="L0", output_dir=str(reg_dir))
    _write_card(shifts_dir, "l0-new", parent_conversation_id="l0-old")
    _write_card(shifts_dir, "l1-rebound", level="L1", parent_conversation_id="l0-new")
    (reg_dir / "l2_registry.json").write_text(
        json.dumps(
            {
                "conversations": [
                    {"conversation_id": "l0-new", "level": "L0", "parent_conversation_id": "l0-old"},
                    {"conversation_id": "l1-rebound", "level": "L1", "parent_conversation_id": "l0-old"},
                ]
            }
        ),
        encoding="utf-8",
    )

    skipped = []
    desc = org_bus_supervisor.discover_descendant_cids(
        "l0-old",
        shifts_dir=str(shifts_dir),
        skipped_out=skipped,
    )
    assert desc == []
    assert skipped == ["l0-new"]


def test_unretire_clears_nested_titles_and_tags_so_is_retired_entry_is_false(tmp_path):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    card_path = _write_card(
        shifts_dir,
        "cid-nested",
        level="L0",
        status="retired",
        active=False,
        retired=True,
        retired_utc="2026-12-20T00:00:00Z",
        archived=True,
        title="[SHIFT-ENDED] [shift-ended] Nested Shift",
        tags=["l0", "shift-ended", "keep"],
        annotations={
            "title": "[SHIFT-ENDED] Nested Shift",
            "tags": ["SHIFT-ENDED", "l0"],
            "archived": True,
        },
    )
    _, fake_cs = _make_unretire_cs("[SHIFT-ENDED] Nested Shift", ["l0", "shift-ended"])

    org_bus_supervisor.unretire_conversation_quiet(
        "cid-nested",
        shifts_dir=str(shifts_dir),
        call_cs_fn=fake_cs,
    )

    card = json.loads(card_path.read_text(encoding="utf-8"))
    assert card["title"] == "Nested Shift"
    assert card["tags"] == ["l0", "keep"]
    assert card["annotations"]["title"] == "Nested Shift"
    assert card["annotations"]["tags"] == ["l0"]
    assert card["annotations"]["archived"] is False
    assert org_bus_supervisor.is_retired_entry(card) is False


def test_update_card_locked_aborts_on_identity_change(tmp_path):
    cp = _write_card(tmp_path, "cid-expected", level="L0", status="active")
    # Simulate another writer swapping the card's conversation_id before lock completes.
    cp.write_text(json.dumps({"conversation_id": "cid-other", "status": "active"}), encoding="utf-8")

    wrote = org_bus_supervisor._update_card_locked(
        cp,
        expected_cid="cid-expected",
        mutate_fn=lambda d: (d.__setitem__("status", "retired") or True),
    )
    assert wrote is False
    assert json.loads(cp.read_text(encoding="utf-8")) == {"conversation_id": "cid-other", "status": "active"}


# ---------------------------------------------------------------------------
# Wave 13.4 — L0 auto allow_l0, manifest brief_file, watch --timeout, retire --cid
# ---------------------------------------------------------------------------


def _write_repo_project_config(repo: pathlib.Path, project_id: str = "proj-w13-4") -> None:
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(
        json.dumps({"antigravity_project_id": project_id}),
        encoding="utf-8",
    )


def test_launch_one_l0_auto_enables_allow_l0_for_neon_xhigh(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _write_repo_project_config(repo)
    brief = tmp_path / "brief.md"
    brief.write_text("# L0 Shift\n", encoding="utf-8")
    shifts_dir = tmp_path / "shifts"
    calls = []

    def fake_call_cs(method, payload, timeout=None):
        if method == "CreateConversation":
            calls.append(payload)
            return {"conversation": {"id": f"cid-l0-{len(calls)}", "model": payload["model"]}}
        return {"ok": True}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    monkeypatch.delenv("FRACTALPUS_PROJECT_ID", raising=False)

    # Default model on L0 (no --model, no --allow-l0-model) resolves cleanly to configured L0 default
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py", "launch-one",
            "--slot", "l0_default",
            "--title", "L0 Default",
            "--level", "L0",
            "--brief-file", str(brief),
            "--output-dir", str(tmp_path / "out_default"),
            "--repo-root", str(repo),
            "--shifts-dir", str(shifts_dir),
            "--no-gh-issue",
        ],
    )
    assert org_bus.main() == 0
    assert calls[-1]["model"] == org_bus.resolve_default_model("l0", cwd=repo)

    # Explicit L0-only model on L0 without --allow-l0-model also succeeds
    cfg = config_loader.load_config(cwd=repo)
    child_banned = tuple(s.lower() for s in cfg["banned_models"]["child_only_substrings"])
    l0_only_model = next(
        m for m in cfg["models"]["allowed_l0_models"]
        if any(s in m.lower() for s in child_banned)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py", "launch-one",
            "--slot", "l0_explicit",
            "--title", "L0 Explicit",
            "--level", "L0",
            "--model", l0_only_model,
            "--brief-file", str(brief),
            "--output-dir", str(tmp_path / "out_explicit"),
            "--repo-root", str(repo),
            "--shifts-dir", str(shifts_dir),
            "--no-gh-issue",
        ],
    )
    assert org_bus.main() == 0
    assert calls[-1]["model"] == l0_only_model

    # Non-L0 levels still reject child-only banned L0 model
    for lvl in ("L1", "L2", "L3", "worker"):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "org_bus.py", "launch-one",
                "--slot", f"bad_{lvl.lower()}",
                "--title", f"Bad {lvl}",
                "--level", lvl,
                "--model", l0_only_model,
                "--brief-file", str(brief),
                "--output-dir", str(tmp_path / f"out_{lvl.lower()}"),
                "--repo-root", str(repo),
                "--shifts-dir", str(shifts_dir),
                "--no-gh-issue",
            ],
        )
        with pytest.raises(ValueError, match="forbidden"):
            org_bus.main()

    assert len(calls) >= 2


def test_launch_manifest_l0_auto_allow_l0_and_brief_file_alias(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _write_repo_project_config(repo)
    brief_a = tmp_path / "brief_a.md"
    brief_a.write_text("# L0 Brief File\n", encoding="utf-8")
    brief_b = tmp_path / "brief_b.md"
    brief_b.write_text("# L2 Brief Path\n", encoding="utf-8")
    shifts_dir = tmp_path / "shifts"
    calls = []

    def fake_call_cs(method, payload, timeout=None):
        if method == "CreateConversation":
            calls.append(payload)
            return {"conversation": {"id": f"cid-m-{len(calls)}", "model": payload["model"]}}
        return {"ok": True}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    monkeypatch.delenv("FRACTALPUS_PROJECT_ID", raising=False)

    l0_model = org_bus.resolve_default_model("l0", cwd=repo)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "no_gh_issue": True,
                "conversations": [
                    {
                        "slot": "l0_from_manifest",
                        "title": "L0 Manifest",
                        "level": "L0",
                        "model": l0_model,
                        "brief_file": str(brief_a),
                        "output_dir": str(tmp_path / "out_l0"),
                    },
                    {
                        "slot": "l2_from_manifest",
                        "title": "L2 Manifest",
                        "level": "L2",
                        "brief_path": str(brief_b),
                        "output_dir": str(tmp_path / "out_l2"),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py", "launch",
            "--manifest", str(manifest_path),
            "--repo-root", str(repo),
            "--shifts-dir", str(shifts_dir),
        ],
    )
    assert org_bus.main() == 0
    assert len(calls) >= 2
    by_title = {c["title"]: c for c in calls}
    assert by_title["L0 Manifest"]["model"] == l0_model


def test_watch_timeout_alias_and_max_wait_default(monkeypatch):
    seen = []

    def fake_watch(args):
        seen.append(args.max_wait)
        return 0

    monkeypatch.setattr(org_bus, "cmd_watch", fake_watch)

    for argv in (
        ["org_bus.py", "watch", "--manifest", "m.json", "--timeout", "42"],
        ["org_bus.py", "watch", "--manifest", "m.json", "--max-wait", "17"],
        ["org_bus.py", "watch", "--manifest", "m.json"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        assert org_bus.main() == 0

    assert seen == [42.0, 17.0, 1800.0]


def test_retire_cid_alias_matches_conversation_id(monkeypatch, capsys):
    calls = []

    def fake_retire(cid, **kwargs):
        calls.append((cid, kwargs))
        return {"retired": cid, "archived": kwargs.get("archive")}

    monkeypatch.setattr(org_bus, "retire_conversation_tree", fake_retire)

    monkeypatch.setattr(sys, "argv", ["org_bus.py", "retire", "--cid", "cid-alias-1"])
    assert org_bus.main() == 0
    out_alias = json.loads(capsys.readouterr().out)

    monkeypatch.setattr(sys, "argv", ["org_bus.py", "retire", "--conversation-id", "cid-alias-1"])
    assert org_bus.main() == 0
    out_canon = json.loads(capsys.readouterr().out)

    assert len(calls) >= 2
    assert calls[0] == calls[1]
    assert calls[0][0] == "cid-alias-1"
    assert out_alias == out_canon
