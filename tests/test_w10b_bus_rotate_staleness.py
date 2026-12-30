"""Regression tests for Wave 10B Lane 3: B2-15, B2-16, B2-17A, B2-17B."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fractalpus.bus import rebind as bus_rebind
from fractalpus.bus import rotate as bus_rotate
from fractalpus.bus.retire_cells import commands as retire_commands
from hooks import shift_staleness_guard

UUID_OLD = "11111111-1111-4111-8111-111111111111"
UUID_NEW = "22222222-2222-4222-8222-222222222222"
UUID_CHILD_ACTIVE = "33333333-3333-4333-8333-333333333333"
UUID_CHILD_FLAT = "44444444-4444-4444-8444-444444444444"
UUID_L0 = "55555555-5555-4555-8555-555555555555"


def _write_card(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def test_b2_16_default_launch_successor_uses_canonical_parser(tmp_path: Path) -> None:
    """Default bus rotate successor launch must populate project_id, tags, no_gh_issue via canonical parser."""
    captured: dict[str, Any] = {}

    def _fake_cmd_launch_one(ns: argparse.Namespace) -> int:
        # Assert attributes that previously crashed with AttributeError
        captured["project_id"] = ns.project_id
        captured["tags"] = ns.tags
        captured["no_gh_issue"] = ns.no_gh_issue
        captured["level"] = ns.level
        captured["slot"] = ns.slot
        captured["title"] = ns.title
        captured["allow_l0_model"] = ns.allow_l0_model
        captured["brief_file"] = ns.brief_file
        captured["has_parent_cid"] = hasattr(ns, "parent_cid")
        captured["has_owned_glob"] = hasattr(ns, "owned_glob")
        captured["has_disk_warn_gb"] = hasattr(ns, "disk_warn_gb")
        print(json.dumps({"conversation_id": UUID_NEW}))
        return 0

    fake_ob = SimpleNamespace(
        COMPOSABLE_ROLES=("coordinator", "researcher", "builder", "skeptic"),
        cmd_launch_one=_fake_cmd_launch_one,
    )

    res = bus_rotate._default_launch_successor(
        ob=fake_ob,
        level="L0",
        role="coordinator",
        slot="l0-successor",
        title="[L0] Successor",
        brief_file="",
        brief="inline handoff brief",
        model="",
        repo_root=str(tmp_path),
        shifts_dir=str(tmp_path / ".ops" / "shifts"),
        from_cid=UUID_OLD,
        project_id="proj-123",
        tags="l0,rotation",
        no_gh_issue=True,
    )

    assert res["ok"] is True
    assert res["conversation_id"] == UUID_NEW
    assert captured["project_id"] == "proj-123"
    assert captured["tags"] == "l0,rotation"
    assert captured["no_gh_issue"] is True
    assert captured["allow_l0_model"] is True
    assert captured["has_parent_cid"] is True
    assert captured["has_owned_glob"] is True
    assert captured["has_disk_warn_gb"] is True
    assert captured["brief_file"].endswith("rotate_brief.md")


def test_b2_16_run_atomic_rotate_forwards_project_id(tmp_path: Path) -> None:
    """run_atomic_rotate must forward project_id to launch_fn."""
    seen_kwargs: dict[str, Any] = {}

    def _fake_launch(**kwargs: Any) -> dict[str, Any]:
        seen_kwargs.update(kwargs)
        return {"ok": True, "conversation_id": UUID_NEW, "rc": 0}

    def _fake_rebind(**kwargs: Any) -> tuple[dict[str, Any], int]:
        return {"discovered_count": 0, "rebound": [], "unchanged": [], "skipped": [], "notify_errors": []}, 0

    def _fake_retire(**kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "rc": 0}

    payload, rc = bus_rotate.run_atomic_rotate(
        from_cid=UUID_OLD,
        project_id="proj-forward",
        repo_root=str(tmp_path),
        launch_fn=_fake_launch,
        rebind_fn=_fake_rebind,
        retire_fn=_fake_retire,
    )

    assert rc == 0
    assert payload["ok"] is True
    assert seen_kwargs["project_id"] == "proj-forward"


def test_b2_17a_no_retire_honored_in_legacy_cmd_rotate(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    """Legacy handoff cmd_rotate must NEVER call rotate_conversation when --no-retire is set."""
    handoff_dir = tmp_path / "handoff"
    handoff_dir.mkdir(parents=True)
    called = {"rotate_conversation": False, "reap": False}

    def _fail_rotate_conversation(*args: Any, **kwargs: Any) -> dict[str, Any]:
        called["rotate_conversation"] = True
        raise AssertionError("rotate_conversation must not be called when --no-retire is set")

    def _fail_reap(*args: Any, **kwargs: Any) -> None:
        called["reap"] = True
        raise AssertionError("_best_effort_reap_orphans must not be called when --no-retire is set")

    fake_ob = SimpleNamespace(
        org_bus_supervisor=SimpleNamespace(rotate_conversation=_fail_rotate_conversation),
        _best_effort_reap_orphans=_fail_reap,
        call_cs=None,
        _resolve_shifts_dir_for_manifest=None,
        _atomic_write_json=None,
    )

    args = argparse.Namespace(
        from_cid=UUID_OLD,
        new_cid=UUID_NEW,
        handoff_dir=str(handoff_dir),
        trigger="yellow",
        no_retire=True,
        archive=True,
        recursive=True,
        dry_run=False,
        shifts_dir=str(tmp_path / ".ops" / "shifts"),
        repo_root=str(tmp_path),
        manifest="",
        registry_json="",
        prefix="[SHIFT-ENDED]",
        exclude_cid=[],
    )

    rc = retire_commands.cmd_rotate(args, resolve_org_bus_fn=lambda: fake_ob)
    out = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert out["ok"] is True
    assert out["no_retire"] is True
    assert out["retire_skipped"] is True
    assert called["rotate_conversation"] is False
    assert called["reap"] is False


def test_b2_17a_no_retire_honored_in_atomic_rotate(tmp_path: Path) -> None:
    """Atomic rotate must skip retire when no_retire=True."""
    retire_called = {"called": False}

    def _fake_retire(**kwargs: Any) -> dict[str, Any]:
        retire_called["called"] = True
        return {"ok": True, "rc": 0}

    def _fake_rebind(**kwargs: Any) -> tuple[dict[str, Any], int]:
        return {"discovered_count": 0, "rebound": [], "unchanged": [], "skipped": [], "notify_errors": []}, 0

    payload, rc = bus_rotate.run_atomic_rotate(
        from_cid=UUID_OLD,
        new_cid=UUID_NEW,
        no_retire=True,
        rebind_fn=_fake_rebind,
        retire_fn=_fake_retire,
    )

    assert rc == 0
    assert payload["ok"] is True
    assert retire_called["called"] is False
    retire_step = next(s for s in payload["steps"] if s["step"] == "retire")
    assert retire_step["status"] == "skipped"
    assert retire_step["reason"] == "no_retire_flag"


def test_b2_17b_rebind_discovers_shifts_active_children(tmp_path: Path, monkeypatch: Any) -> None:
    """rebind_children must discover and rebind valid UUID children in canonical shifts/active/."""
    shifts_dir = tmp_path / "external-ops" / "shifts"
    active_card = _write_card(
        shifts_dir / "active" / f"{UUID_CHILD_ACTIVE}.json",
        {
            "conversation_id": UUID_CHILD_ACTIVE,
            "parent_conversation_id": UUID_OLD,
            "slot": "child-active",
            "level": "L1",
            "status": "active",
        },
    )
    flat_card = _write_card(
        shifts_dir / f"{UUID_CHILD_FLAT}.json",
        {
            "conversation_id": UUID_CHILD_FLAT,
            "parent_conversation_id": UUID_OLD,
            "slot": "child-flat",
            "level": "L1",
            "status": "active",
        },
    )

    staged_seen: list[str] = []

    def _fake_sup_rebind(**kwargs: Any) -> tuple[dict[str, Any], int]:
        sdir = Path(kwargs["shifts_dir"])
        staged_files = sorted(p.name for p in sdir.glob("*.json"))
        staged_seen.extend(staged_files)
        staged_map = kwargs.get("staged_card_paths") or {}
        return (
            {
                "action": "rebind",
                "discovered_count": len(staged_files),
                "rebound": [
                    {
                        "conversation_id": UUID_CHILD_ACTIVE,
                        "cards_updated": [str(sdir / f"{UUID_CHILD_ACTIVE}.json")],
                    },
                    {
                        "conversation_id": UUID_CHILD_FLAT,
                        "cards_updated": [str(sdir / f"{UUID_CHILD_FLAT}.json")],
                    },
                ],
                "unchanged": [],
                "skipped": [],
                "notify_errors": [],
                "staged_keys": len(staged_map),
            },
            0,
        )

    fake_ob = SimpleNamespace(
        _warn_non_uuid_cid=lambda *a, **k: "",
        _check_matching_done_sentinel=lambda *a, **k: (False, ""),
        get_conv_state=lambda cid: "RUNNING",
        send_conversation_message=lambda cid, text: {"sent": True},
        _parse_http_status=lambda s: None,
        _resolve_shifts_dir_for_manifest=lambda *a, **k: shifts_dir,
        _is_retired_card=lambda c: False,
        normalize_bus_level=lambda lv: str(lv or "").lower(),
        resolve_project_id=lambda *a, **k: "proj",
        _atomic_write_json=lambda *a, **k: None,
        _enrich_rebind_receipts=lambda res, receipts: res,
        org_bus_supervisor=SimpleNamespace(rebind_children=_fake_sup_rebind),
    )

    monkeypatch.setattr(bus_rebind, "resolve_org_bus", lambda *a, **k: fake_ob)

    res, rc = bus_rebind.rebind_children(
        from_parent_cid=UUID_OLD,
        new_parent_cid=UUID_NEW,
        shifts_dir=str(shifts_dir),
        no_notify=True,
    )

    assert rc == 0
    assert f"{UUID_CHILD_ACTIVE}.json" in staged_seen
    assert f"{UUID_CHILD_FLAT}.json" in staged_seen
    assert res["discovered_count"] == 2
    active_updated = res["rebound"][0]["cards_updated"][0]
    flat_updated = res["rebound"][1]["cards_updated"][0]
    assert Path(active_updated).resolve() == active_card.resolve()
    assert Path(flat_updated).resolve() == flat_card.resolve()


def test_b2_17b_incomplete_rebind_aborts_before_retire(tmp_path: Path) -> None:
    """run_atomic_rotate must refuse to retire outgoing parent when rebind reconciliation is incomplete."""
    retire_called = {"called": False}

    def _fake_rebind(**kwargs: Any) -> tuple[dict[str, Any], int]:
        return (
            {
                "action": "rebind",
                "discovered_count": 2,
                "rebound": [{"conversation_id": UUID_CHILD_FLAT}],
                "unchanged": [],
                "skipped": [],
                "notify_errors": [],
            },
            0,
        )

    def _fake_retire(**kwargs: Any) -> dict[str, Any]:
        retire_called["called"] = True
        return {"ok": True, "rc": 0}

    payload, rc = bus_rotate.run_atomic_rotate(
        from_cid=UUID_OLD,
        new_cid=UUID_NEW,
        rebind_fn=_fake_rebind,
        retire_fn=_fake_retire,
    )

    assert rc == 1
    assert payload["ok"] is False
    assert "incomplete rebind reconciliation" in payload["error"]
    assert retire_called["called"] is False


def test_b2_15_external_active_card_resolves_l0_budget(tmp_path: Path, monkeypatch: Any) -> None:
    """Canonical external shifts/active/<cid>.json L0 card must resolve to L0 budget (450), not interactive default L1 (175)."""
    repo_root = tmp_path / "repo"
    ext_ops = tmp_path / "external-ops"
    (repo_root / ".ops").mkdir(parents=True)
    _write_card(
        ext_ops / "shifts" / "active" / f"{UUID_L0}.json",
        {
            "conversation_id": UUID_L0,
            "level": "L0",
            "role": "coordinator",
            "status": "active",
        },
    )
    (repo_root / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "paths": {"ops_runtime_dir": str(ext_ops)},
                "interactive_defaults": {"level": "L1"},
                "shift_budgets": {
                    "by_level": {
                        "L0": {"red_steps": 450},
                        "L1": {"red_steps": 175},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # Simulate pcp_engine.resolve_shift_card missing the external active card and falling back to interactive_default.
    monkeypatch.setattr(
        shift_staleness_guard.pcp_engine,
        "resolve_shift_card",
        lambda **kwargs: ({"level": "L1"}, "interactive_default"),
    )

    payload = {
        "conversationId": UUID_L0,
        "cwd": str(repo_root),
        "workspacePaths": [str(repo_root)],
    }

    level = shift_staleness_guard._resolve_conversation_level(payload)
    assert level == "L0"

    thresholds = shift_staleness_guard._load_thresholds(str(repo_root), level=level)
    assert thresholds["red_steps"] == 450
