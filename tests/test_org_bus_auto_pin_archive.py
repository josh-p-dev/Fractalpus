"""Unit tests for auto-pinning active L0/L1, default archive + recursive subtree retire,
shift-rotation pin/retire hygiene, and the ephemeral_conversation context manager.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import org_bus  # noqa: E402
import org_bus_supervisor  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_user_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "FRACTALPUS_USER_CONFIG",
        str(tmp_path / "nonexistent_user_config.json"),
    )


def _clear_org_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_CONVERSATION_ID",
    ):
        monkeypatch.delenv(key, raising=False)


def _write_repo_config(repo: Path, cfg: dict[str, Any]) -> None:
    ops = repo / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Auto-pin rules & create_full_conversation / launch / launch-one
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "is_sniper", "ephemeral", "expected"),
    [
        ("L0", False, False, True),
        ("l0", False, False, True),
        ("L1", False, False, True),
        ("l1", False, False, True),
        ("L2", False, False, False),
        ("L3", False, False, False),
        ("worker", False, False, False),
        ("L0", True, False, False),
        ("L1", True, False, False),
        ("L0", False, True, False),
        ("L1", False, True, False),
    ],
)
def test_should_auto_pin_level_matrix(
    level: str,
    is_sniper: bool,
    ephemeral: bool,
    expected: bool,
) -> None:
    assert org_bus._should_auto_pin_level(level, is_sniper=is_sniper, ephemeral=ephemeral) is expected
    assert org_bus_supervisor._should_auto_pin_level(level, is_sniper=is_sniper, ephemeral=ephemeral) is expected


@pytest.mark.parametrize(
    ("exc_msg", "expected"),
    [
        ("ConversationService/GetConversation HTTP 404: missing", True),
        ("rpc error: code = NOT_FOUND", True),
        ("conversation not found", True),
        ("ConversationService/GetConversation HTTP 500: boom", False),
        ("timeout", False),
    ],
)
def test_is_not_found_error(exc_msg: str, expected: bool) -> None:
    assert org_bus._is_not_found_error(RuntimeError(exc_msg)) is expected
    assert org_bus_supervisor._is_not_found_error(RuntimeError(exc_msg)) is expected


def test_create_full_conversation_legacy_default_emits_no_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"antigravity_project_id": "proj-pin"})
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        return {"conversation": {"id": "cid-legacy-1", "model": payload["model"]}}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    worker_model = org_bus.resolve_default_model("worker", cwd=repo)
    conv, used = org_bus.create_full_conversation(
        project_id="proj-pin",
        title="Legacy Direct",
        model=worker_model,
        tags=["legacy"],
        prompt_text="hi",
        cwd=repo,
    )
    assert conv["id"] == "cid-legacy-1"
    assert used == worker_model
    assert [m for m, _ in calls] == ["CreateConversation"]


def test_create_full_conversation_auto_pin_and_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"antigravity_project_id": "proj-pin"})
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        if method == "CreateConversation":
            return {"conversation": {"id": f"cid-{len(calls)}", "model": payload["model"]}}
        return {"ok": True}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)

    # L1 -> pinned=True, archived=False
    worker_model = org_bus.resolve_default_model("worker", cwd=repo)
    org_bus.create_full_conversation(
        project_id="proj-pin",
        title="L1 Lead",
        model=worker_model,
        tags=["l1"],
        prompt_text="go",
        cwd=repo,
        level="L1",
    )
    assert calls[-1][0] == "UpdateConversation"
    assert calls[-1][1]["annotations"]["pinned"] is True
    assert calls[-1][1]["annotations"]["archived"] is False

    # L1 sniper -> pinned=False
    calls.clear()
    org_bus.create_full_conversation(
        project_id="proj-pin",
        title="L1 Sniper",
        model=worker_model,
        tags=["sniper"],
        prompt_text="go",
        cwd=repo,
        level="L1",
        is_sniper=True,
    )
    assert calls[-1][0] == "UpdateConversation"
    assert calls[-1][1]["annotations"]["pinned"] is False
    assert calls[-1][1]["annotations"]["archived"] is False

    # L0 ephemeral -> pinned=False
    calls.clear()
    org_bus.create_full_conversation(
        project_id="proj-pin",
        title="L0 Ephemeral",
        model=worker_model,
        tags=["eph"],
        prompt_text="go",
        cwd=repo,
        level="L0",
        ephemeral=True,
    )
    assert calls[-1][0] == "UpdateConversation"
    assert calls[-1][1]["annotations"]["pinned"] is False
    assert calls[-1][1]["annotations"]["archived"] is False

    # Explicit auto_pin=True overrides L3
    calls.clear()
    org_bus.create_full_conversation(
        project_id="proj-pin",
        title="Pinned L3",
        model=worker_model,
        tags=["l3"],
        prompt_text="go",
        cwd=repo,
        level="L3",
        auto_pin=True,
    )
    assert calls[-1][0] == "UpdateConversation"
    assert calls[-1][1]["annotations"]["pinned"] is True
    assert calls[-1][1]["annotations"]["archived"] is False


def test_launch_one_and_launch_manifest_auto_pin_by_level(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"antigravity_project_id": "proj-pin-cli"})
    brief = tmp_path / "brief.md"
    brief.write_text("# Task\n", encoding="utf-8")
    shifts_dir = tmp_path / "shifts"
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        if method == "CreateConversation":
            return {"conversation": {"id": f"cid-c-{len(calls)}", "model": payload["model"]}}
        return {"ok": True}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)

    # launch-one L0 -> pinned=True
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py", "launch-one",
            "--slot", "l0_shift",
            "--title", "L0 Shift",
            "--level", "L0",
            "--brief-file", str(brief),
            "--output-dir", str(tmp_path / "out_l0"),
            "--repo-root", str(repo),
            "--shifts-dir", str(shifts_dir),
            "--no-gh-issue",
        ],
    )
    assert org_bus.main() == 0
    updates = [p for m, p in calls if m == "UpdateConversation"]
    assert len(updates) == 1
    assert updates[0]["annotations"]["pinned"] is True
    assert updates[0]["annotations"]["archived"] is False

    # launch manifest with L1 (pinned=True) and L3 (pinned=False)
    calls.clear()
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "no_gh_issue": True,
                "conversations": [
                    {
                        "slot": "l1_lead",
                        "title": "L1 Lead",
                        "level": "L1",
                        "brief_path": str(brief),
                        "output_dir": str(tmp_path / "out_m1"),
                    },
                    {
                        "slot": "l3_leaf",
                        "title": "L3 Leaf",
                        "level": "L3",
                        "brief_path": str(brief),
                        "output_dir": str(tmp_path / "out_m3"),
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
    updates_m = [p for m, p in calls if m == "UpdateConversation"]
    assert len(updates_m) >= 2
    by_title = {u["annotations"]["title"]: u["annotations"] for u in updates_m}
    assert by_title["L1 Lead"]["pinned"] is True
    assert by_title["L1 Lead"]["archived"] is False
    assert by_title["L3 Leaf"]["pinned"] is False
    assert by_title["L3 Leaf"]["archived"] is False


# ---------------------------------------------------------------------------
# 2. Shift rotation & close-wave defaults
# ---------------------------------------------------------------------------


def test_rotate_shift_retires_old_and_pins_new(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"antigravity_project_id": "proj-rot"})
    hf_out = tmp_path / "handoff"
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        if method == "GetConversation":
            return {
                "conversation": {
                    "id": payload["conversationId"],
                    "annotations": {"title": "L0 Shift Old", "pinned": True, "tags": ["l0"]},
                }
            }
        return {"ok": True}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        org_bus,
        "collect_live_shift_snapshot",
        lambda **kwargs: {
            "collected_utc": "2026-12-20T00:00:00Z",
            "repo_root": str(repo),
            "ops_dir": str(tmp_path / "ops"),
            "git_head": "abc1234",
            "git_status": "## feat/test",
            "worktrees": [],
            "open_prs": [],
            "open_issues": [],
            "children": [],
        },
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py", "rotate-shift",
            "--shift-id", "rot-1",
            "--role-level", "L0",
            "--conversation-id", "cid-old-l0",
            "--new-conversation-id", "cid-new-l0",
            "--repo-root", str(repo),
            "--shifts-dir", str(shifts_dir),
            "--handoff-out", str(hf_out),
        ],
    )
    assert org_bus.main() == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["handoff_valid"] is True
    assert len(receipt["retired"]) == 1
    assert receipt["retired"][0]["retired"] == "cid-old-l0"
    assert receipt["retired"][0]["archived"] is True
    assert receipt["pinned_new"] == {"conversation_id": "cid-new-l0", "pinned": True}

    updates = [(p["conversationId"], p["annotations"]) for m, p in calls if m == "UpdateConversation"]
    assert updates[0][0] == "cid-old-l0"
    assert updates[0][1]["pinned"] is False
    assert updates[0][1]["archived"] is True
    assert updates[1][0] == "cid-new-l0"
    assert updates[1][1]["pinned"] is True
    assert updates[1][1]["archived"] is False


def test_close_wave_defaults_to_archive_true(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"antigravity_project_id": "proj-cw"})
    hf_out = tmp_path / "handoff_cw"
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        if method == "GetConversation":
            return {
                "conversation": {
                    "id": payload["conversationId"],
                    "annotations": {"title": "Done Child", "pinned": True, "tags": []},
                }
            }
        return {"ok": True}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        org_bus,
        "collect_live_shift_snapshot",
        lambda **kwargs: {
            "collected_utc": "2026-12-20T00:00:00Z",
            "repo_root": str(repo),
            "ops_dir": str(tmp_path / "ops"),
            "git_head": "abc1234",
            "git_status": "## feat/test",
            "worktrees": [],
            "open_prs": [],
            "open_issues": [],
            "children": [{"slot": "c1", "conversation_id": "cid-done-1", "done_ok": True, "done_state": "DONE"}],
        },
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py", "close-wave",
            "--wave", "wave-11",
            "--repo-root", str(repo),
            "--shifts-dir", str(shifts_dir),
            "--handoff-out", str(hf_out),
        ],
    )
    assert org_bus.main() == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["retired"][0]["archived"] is True
    upd = [p for m, p in calls if m == "UpdateConversation"][0]
    assert upd["annotations"]["pinned"] is False
    assert upd["annotations"]["archived"] is True


# ---------------------------------------------------------------------------
# 3. Recursive descendant discovery & subtree retirement
# ---------------------------------------------------------------------------


def test_recursive_subtree_archive_all_sources_cycles_and_404(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    l1_out = tmp_path / "l1_out"
    l1_out.mkdir()
    l2_out = tmp_path / "l2_out"
    l2_out.mkdir()

    # L1 card in shifts_dir (with cycle back to L2a to test cycle safety)
    (shifts_dir / "cid-l1.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-l1",
                "parent_conversation_id": "cid-l2-card",
                "output_dir": str(l1_out),
            }
        ),
        encoding="utf-8",
    )
    # Source (a): shift card child
    (shifts_dir / "cid-l2-card.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-l2-card",
                "parent_conversation_id": "cid-l1",
                "output_dir": str(l2_out),
            }
        ),
        encoding="utf-8",
    )
    # Source (b): child registry under L1 output_dir (omits parent CID)
    (l1_out / "l2_r2_registry.json").write_text(
        json.dumps({"conversations": [{"slot": "l2_reg", "conversation_id": "cid-l2-reg"}]}),
        encoding="utf-8",
    )
    # Source (b): child registry under L2 output_dir -> L3 grandchild (404)
    (l2_out / "l3_registry.json").write_text(
        json.dumps({"conversations": [{"slot": "l3_gone", "conversation_id": "cid-l3-404"}]}),
        encoding="utf-8",
    )
    # Shift card for the 404 descendant so we verify it STILL gets stamped retired
    (shifts_dir / "cid-l3-404.json").write_text(
        json.dumps({"conversation_id": "cid-l3-404", "parent_conversation_id": "cid-l2-card"}),
        encoding="utf-8",
    )
    # Ignored files in l1_out
    (l1_out / "pcp_card.json").write_text(json.dumps({"conversation_id": "cid-should-ignore-1"}), encoding="utf-8")
    (l1_out / "DONE.json").write_text(json.dumps({"conversation_id": "cid-should-ignore-2"}), encoding="utf-8")
    (l1_out / "manifest_telemetry_x.json").write_text(
        json.dumps({"conversations": [{"conversation_id": "cid-should-ignore-3"}]}),
        encoding="utf-8",
    )

    # Source (c): child_manifest on L2-reg pointing to L3-ok
    child_manifest = tmp_path / "child_manifest.json"
    child_manifest.write_text(
        json.dumps(
            {
                "conversations": [
                    {
                        "slot": "l3_ok",
                        "conversation_id": "cid-l3-ok",
                        "parent_conversation_id": "cid-l2-reg",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (shifts_dir / "cid-l2-reg.json").write_text(
        json.dumps({"conversation_id": "cid-l2-reg", "child_manifest": str(child_manifest)}),
        encoding="utf-8",
    )

    # Verify BFS ordering and cycle safety directly
    found = org_bus_supervisor.discover_descendant_cids("cid-l1", shifts_dir=str(shifts_dir))
    assert "cid-l1" not in found
    assert set(found) == {"cid-l2-card", "cid-l2-reg", "cid-l3-404", "cid-l3-ok"}
    assert found.index("cid-l2-card") < found.index("cid-l3-404")

    updated: dict[str, dict[str, Any]] = {}

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        cid = payload["conversationId"]
        if cid == "cid-l3-404":
            raise RuntimeError("ConversationService/GetConversation HTTP 404: NOT_FOUND")
        if method == "GetConversation":
            return {"conversation": {"id": cid, "annotations": {"title": f"T-{cid}", "pinned": True, "tags": []}}}
        if method == "UpdateConversation":
            updated[cid] = payload["annotations"]
            return {"ok": True}
        raise AssertionError(f"Unexpected method {method}")

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        sys,
        "argv",
        ["org_bus.py", "retire", "--conversation-id", "cid-l1", "--shifts-dir", str(shifts_dir)],
    )
    assert org_bus.main() == 0
    receipt = json.loads(capsys.readouterr().out)

    assert receipt["retired"] == "cid-l1"
    assert receipt["archived"] is True
    assert receipt["descendants_skipped_404"] == ["cid-l3-404"]
    assert "descendant_errors" not in receipt
    assert {d["retired"] for d in receipt["descendants_retired"]} == {"cid-l2-card", "cid-l2-reg", "cid-l3-ok"}
    for cid in ("cid-l1", "cid-l2-card", "cid-l2-reg", "cid-l3-ok"):
        assert updated[cid]["pinned"] is False
        assert updated[cid]["archived"] is True

    # 404 descendant's shift card was still stamped retired
    card_404 = json.loads((shifts_dir / "cid-l3-404.json").read_text(encoding="utf-8"))
    assert card_404.get("retired") is True
    assert card_404.get("archived") is True


def test_retire_no_recursive_and_no_archive_and_leaf_receipt_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_org_env(monkeypatch)
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "cid-parent.json").write_text(json.dumps({"conversation_id": "cid-parent"}), encoding="utf-8")
    (shifts_dir / "cid-child.json").write_text(
        json.dumps({"conversation_id": "cid-child", "parent_conversation_id": "cid-parent"}),
        encoding="utf-8",
    )

    touched: list[tuple[str, dict[str, Any]]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        cid = payload["conversationId"]
        if method == "GetConversation":
            return {"conversation": {"id": cid, "annotations": {"title": cid, "pinned": True, "tags": []}}}
        touched.append((cid, payload["annotations"]))
        return {"ok": True}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus.py", "retire",
            "--conversation-id", "cid-parent",
            "--shifts-dir", str(shifts_dir),
            "--no-recursive",
            "--no-archive",
        ],
    )
    assert org_bus.main() == 0
    receipt = json.loads(capsys.readouterr().out)
    assert set(receipt.keys()) == {"retired", "new_title", "archived", "cards_updated", "retired_utc"}
    assert receipt["archived"] is False
    assert [cid for cid, _ in touched] == ["cid-parent"]
    assert touched[0][1]["pinned"] is False
    assert touched[0][1]["archived"] is False


# ---------------------------------------------------------------------------
# 4. ephemeral_conversation context manager
# ---------------------------------------------------------------------------


def test_ephemeral_conversation_normal_exit_archives_and_unpins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"antigravity_project_id": "proj-eph"})
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        if method == "CreateConversation":
            return {"conversation": {"id": "cid-eph-1", "model": payload["model"]}}
        if method == "GetConversation":
            return {"conversation": {"id": "cid-eph-1", "annotations": {"title": "Ephemeral Job", "tags": ["eph"]}}}
        return {"ok": True}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)

    worker_model = org_bus.resolve_default_model("worker", cwd=repo)
    with org_bus.ephemeral_conversation(
        project_id="proj-eph",
        title="Ephemeral Job",
        model=worker_model,
        tags=["eph"],
        prompt_text="run once",
        level="L1",
        cwd=repo,
    ) as (conv, used_model):
        assert conv["id"] == "cid-eph-1"
        assert used_model == worker_model
        # Created unpinned even though level="L1"
        assert calls[1][0] == "UpdateConversation"
        assert calls[1][1]["annotations"]["pinned"] is False
        assert calls[1][1]["annotations"]["archived"] is False

    # Teardown archived and unpinned with prefixed title + ephemeral-done tag
    final_method, final_payload = calls[-1]
    assert final_method == "UpdateConversation"
    ann = final_payload["annotations"]
    assert ann["pinned"] is False
    assert ann["archived"] is True
    assert ann["title"] == "[EPHEMERAL-DONE] Ephemeral Job"
    assert "ephemeral-done" in ann["tags"]


def test_ephemeral_conversation_exception_still_archives_and_reraises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"antigravity_project_id": "proj-eph"})
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, payload))
        if method == "CreateConversation":
            return {"conversation": {"id": "cid-eph-err", "model": payload["model"]}}
        if method == "GetConversation":
            return {"conversation": {"id": "cid-eph-err", "annotations": {"title": "Boom", "tags": []}}}
        return {"ok": True}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)

    worker_model = org_bus.resolve_default_model("worker", cwd=repo)
    with pytest.raises(RuntimeError, match="caller failure"):
        with org_bus.ephemeral_conversation(
            project_id="proj-eph",
            title="Boom",
            model=worker_model,
            prompt_text="run once",
            cwd=repo,
        ):
            raise RuntimeError("caller failure")

    assert calls[-1][0] == "UpdateConversation"
    assert calls[-1][1]["annotations"]["pinned"] is False
    assert calls[-1][1]["annotations"]["archived"] is True


def test_ephemeral_conversation_404_teardown_does_not_mask(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_org_env(monkeypatch)
    repo = tmp_path / "repo"
    _write_repo_config(repo, {"antigravity_project_id": "proj-eph"})

    def fake_call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "CreateConversation":
            return {"conversation": {"id": "cid-eph-404", "model": payload["model"]}}
        if method == "GetConversation":
            raise RuntimeError("ConversationService/GetConversation HTTP 404: NOT_FOUND")
        return {"ok": True}

    monkeypatch.setattr(org_bus, "call_cs", fake_call_cs)

    worker_model = org_bus.resolve_default_model("worker", cwd=repo)
    # Normal exit with 404 on teardown succeeds cleanly
    with org_bus.ephemeral_conversation(
        project_id="proj-eph",
        title="Vanished",
        model=worker_model,
        prompt_text="run once",
        cwd=repo,
    ):
        pass

    # Exception inside block is NOT masked by 404 teardown
    with pytest.raises(ValueError, match="inner error"):
        with org_bus.ephemeral_conversation(
            project_id="proj-eph",
            title="Vanished",
            model=worker_model,
            prompt_text="run once",
            cwd=repo,
        ):
            raise ValueError("inner error")
