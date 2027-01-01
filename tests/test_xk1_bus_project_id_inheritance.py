"""Behavioral tests for XK-1 (#7428): bus launch / fast_spawn project_id inheritance."""
from __future__ import annotations

import argparse
import json
import pathlib
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.bus.fast_spawn import (
    FastSpawnReceipt,
    _resolve_fast_spawn_project_id,
    fast_spawn,
    handle_launch_one_fast_spawn,
)
from fractalpus.bus.launch_cells import batch_dispatch, single_dispatch


def _make_receipt(slot: str = "xk1-test") -> FastSpawnReceipt:
    return FastSpawnReceipt(
        cold_start_ms=0.0,
        daemon_hit=False,
        worktree_pool_hit=False,
        session_shell_hit=False,
        pool_claim_ms=0.0,
        dispatch_ms=1.0,
        rpc_ms=1.0,
        total_wall_ms=2.0,
        async_enrichment_queued=False,
        conversation_id=str(uuid.uuid4()),
        worktree_path=".",
        slot=slot,
    )


def _write_parent_card(repo_root: pathlib.Path, parent_cid: str, payload: dict[str, Any]) -> pathlib.Path:
    active_dir = repo_root / ".ops" / "shifts" / "active"
    active_dir.mkdir(parents=True, exist_ok=True)
    card_path = active_dir / f"{parent_cid}.json"
    card_path.write_text(json.dumps(payload), encoding="utf-8")
    return card_path


def _write_repo_config(repo_root: pathlib.Path, payload: dict[str, Any]) -> pathlib.Path:
    cfg_dir = repo_root / ".ops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "fractalpus.json"
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")
    return cfg_path


@contextmanager
def _local_rpc_server(response_cid: str) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    seen: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            seen.append(json.loads(raw.decode("utf-8")) if raw else {})
            body = json.dumps({"conversation": {"id": response_cid}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}", seen
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=2.0)


def test_resolve_project_id_precedence_explicit_manifest_parent_env_config(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent_cid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    _write_repo_config(tmp_path, {"antigravity_project_id": "proj-from-config"})
    _write_parent_card(tmp_path, parent_cid, {"project_id": "proj-from-parent"})
    monkeypatch.setenv("ANTIGRAVITY_PROJECT_ID", "proj-from-env")

    # 1. Explicit wins over everything
    assert (
        _resolve_fast_spawn_project_id(
            "proj-explicit",
            repo_root=tmp_path,
            parent_cid=parent_cid,
            manifest={"project_id": "proj-manifest"},
        )
        == "proj-explicit"
    )
    # 2. Manifest beats parent card, env, config
    assert (
        _resolve_fast_spawn_project_id(
            "",
            repo_root=tmp_path,
            parent_cid=parent_cid,
            manifest={"project_id": "proj-manifest"},
        )
        == "proj-manifest"
    )
    # 3. Parent card beats env and config
    assert (
        _resolve_fast_spawn_project_id(
            "",
            repo_root=tmp_path,
            parent_cid=parent_cid,
        )
        == "proj-from-parent"
    )
    # 4. Env beats config when no parent card
    assert _resolve_fast_spawn_project_id("", repo_root=tmp_path) == "proj-from-env"
    # 5. Config used when env is unset
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    assert _resolve_fast_spawn_project_id("", repo_root=tmp_path) == "proj-from-config"


def test_handle_launch_one_fast_spawn_inherits_parent_card_project_id(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    parent_cid = "11111111-2222-4333-8444-555555555555"
    _write_parent_card(tmp_path, parent_cid, {"project_id": "proj-inherited-parent"})
    brief = tmp_path / "brief.md"
    brief.write_text("Mission brief", encoding="utf-8")

    captured: dict[str, Any] = {}

    def _fake_fast_spawn(**kwargs: Any) -> FastSpawnReceipt:
        captured.update(kwargs)
        return _make_receipt(str(kwargs.get("slot") or "s1"))

    args = SimpleNamespace(
        slot="xk1-slot",
        title="Test inheritance",
        repo_root=str(tmp_path),
        brief_file=str(brief),
        parent_cid=parent_cid,
        shifts_dir="",
        level="L3",
        role="builder",
        tags="",
        sniper=False,
        auto_role_layer=False,
        branch_name="",
        daemon_state="",
        rpc_url="",
        model="",
        project_id="",
        allow_synthetic=True,
        dry_run=True,
    )

    with patch("fractalpus.bus.fast_spawn.fast_spawn", side_effect=_fake_fast_spawn):
        rc = handle_launch_one_fast_spawn(args, ob=None)

    assert rc == 0
    assert captured["project_id"] == "proj-inherited-parent"


def test_fast_spawn_rpc_receives_resolved_project_id_from_repo_config(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    _write_repo_config(tmp_path, {"antigravity_project_id": "proj-rpc-config"})
    new_cid = str(uuid.uuid4())

    with _local_rpc_server(new_cid) as (rpc_url, requests_seen):
        receipt = fast_spawn(
            slot="xk1-rpc",
            title="RPC project_id test",
            prompt="hello",
            repo_root=tmp_path,
            use_daemon=False,
            rpc_url=rpc_url,
            project_id="",
            allow_synthetic=False,
            dry_run=False,
        )

    assert receipt.conversation_id == new_cid
    assert len(requests_seen) == 1
    assert requests_seen[0]["projectId"] == "proj-rpc-config"


def test_batch_dispatch_inherits_project_id_from_parent_card_when_proj_id_empty(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    parent_cid = "22222222-3333-4444-8555-666666666666"
    child_cid = "33333333-4444-4555-8666-777777777777"
    _write_parent_card(tmp_path, parent_cid, {"project_id": "proj-batch-parent"})

    captured: dict[str, Any] = {}

    def _fake_dispatch_lane(_ob: Any, _pool: Any, **kwargs: Any) -> tuple[dict[str, Any], str]:
        captured.update(kwargs)
        return {"id": child_cid}, "test-model"

    fake_lf = SimpleNamespace(
        _is_coordinator_lane=lambda _lvl, _role: True,
        _bind_pre_dispatch_context=lambda _ob, **kw: (kw["prompt_text"], {}, None, ""),
        apply_l0_goal_prompt=lambda prompt, **_kw: (prompt, {}),
        _dispatch_lane=_fake_dispatch_lane,
    )
    fake_ob = SimpleNamespace(
        _make_stigmergic_bridge=lambda *_a, **_kw: None,
        _is_budget_or_leakage_error=lambda _exc: False,
        normalize_task_family=lambda x: str(x or ""),
        budget_reserve_launch=lambda *_a, **_kw: (None, None),
        _resolve_env_parent_cid=lambda: "",
    )
    lane: dict[str, Any] = {
        "entry": {
            "slot": "xk1-batch",
            "title": "Batch inheritance",
            "owned_globs": ["fractalpus/bus/fast_spawn.py"],
        },
        "norm_bus_lvl": "l3",
        "pcp_level": "L3",
        "pcp_role": "builder",
        "resolved_model": "test-model",
        "tags": ["l3"],
        "epic_val": "7426",
        "brief_text": "brief",
        "pool_plan": None,
        "manifest_parent_cid": parent_cid,
    }
    args = argparse.Namespace(no_jev=True, no_auto_overlay=True, shifts_dir="", no_central_index=True)

    with patch("fractalpus.bus.launch_cells.batch_dispatch._lf", return_value=fake_lf):
        out_lane, conv, _used_model, exc = batch_dispatch.run_batch_lane_rpc(
            lane,
            args=args,
            ob=fake_ob,
            proj_id="",
            resolved_cwd=tmp_path,
            effective_repo_root=tmp_path,
            budget_ops_dir=tmp_path / ".ops",
            budget_ledger=None,
            budget_lock=threading.Lock(),
            cli_parent_cid=parent_cid,
            architect_cones_summary=None,
            spec_path=None,
        )

    assert exc is None
    assert conv is not None and conv["id"] == child_cid
    assert captured["project_id"] == "proj-batch-parent"
    assert captured["cold_start_card"]["project_id"] == "proj-batch-parent"
    assert out_lane["proj_id"] == "proj-batch-parent"


def test_single_dispatch_inherits_project_id_and_records_on_card_and_rec(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    parent_cid = "44444444-5555-4666-8777-888888888888"
    child_cid = "55555555-6666-4777-8888-999999999999"
    _write_parent_card(tmp_path, parent_cid, {"project_id": "proj-single-parent"})

    captured: dict[str, Any] = {}
    committed: dict[str, Any] = {}

    def _fake_dispatch_lane(_ob: Any, _pool: Any, **kwargs: Any) -> tuple[dict[str, Any], str]:
        captured.update(kwargs)
        return {"id": child_cid}, "test-model"

    def _fake_commit(_reg_path: Any, **kwargs: Any) -> None:
        committed.update(kwargs)

    fake_lf = SimpleNamespace(
        _run_pre_dispatch_stages_parallel=lambda _stages, **_kw: ({}, {}),
        _bind_pre_dispatch_context=lambda _ob, **kw: (kw["prompt_text"], {}, None, ""),
        apply_l0_goal_prompt=lambda prompt, **_kw: (prompt, {}),
        _dispatch_lane=_fake_dispatch_lane,
        _emit_bus_decision_effect=lambda **_kw: None,
    )
    fake_ob = SimpleNamespace(
        get_budget_ledger=lambda _ops: None,
        normalize_task_family=lambda x: str(x or ""),
        _is_budget_or_leakage_error=lambda _exc: False,
        budget_reserve_launch=lambda *_a, **_kw: (None, None),
        budget_finalize_launch=lambda *_a, **_kw: None,
        _commit_reservation_record_locked=_fake_commit,
        _remove_reservation_by_token_locked=lambda *_a, **_kw: None,
    )
    args = argparse.Namespace(
        slot="xk1-single",
        title="Single inheritance",
        project_id="",
        shifts_dir="",
        no_central_index=True,
        no_auto_overlay=True,
        no_jev=True,
        allow_l0_model=False,
        overlay=None,
        squad_id="",
        hat_ids=(),
        specialist_id="",
    )
    ctx: dict[str, Any] = {
        "proj_id": "",
        "out_dir": tmp_path / "out",
        "brief_text": "brief",
        "tags": ["l3"],
        "owned_globs": [],
        "norm_bus_lvl": "l3",
        "pcp_level": "L3",
        "pcp_role": "builder",
        "is_coord_one": False,
        "is_sniper": False,
        "sniper_files": [],
        "epic_val": "7426",
        "raw_issue": "7428",
        "is_no_gh": False,
        "parent_issue_val": "7426",
        "resolved_model": "test-model",
        "launch_dispatch_policy": "",
        "l0_goal_meta": None,
        "raw_goal_arg": None,
        "pcp_parent": parent_cid,
        "resolved_cwd": tmp_path,
        "lane_pool_plan": None,
        "worktree_pool_meta": None,
        "sniper_worktree": None,
        "handoff_from_cid": "",
        "handoff_synthesis_summary": None,
    }

    with patch("fractalpus.bus.launch_cells.single_dispatch._lf", return_value=fake_lf):
        res = single_dispatch.dispatch_launch_one_lane(
            args,
            ob=fake_ob,
            ctx=ctx,
            reg_path=tmp_path / "reg.json",
            reservation_token="tok-1",
            effective_repo_root_one=tmp_path,
            budget_ops_dir=tmp_path / ".ops",
        )

    assert res["cid"] == child_cid
    assert captured["project_id"] == "proj-single-parent"
    assert captured["cold_start_card"]["project_id"] == "proj-single-parent"
    assert res["rec"]["project_id"] == "proj-single-parent"
    assert committed["proj_id"] == "proj-single-parent"
