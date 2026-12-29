"""Behavioral performance and correctness tests for bus retire (#4208)."""
from __future__ import annotations

import http.server
import json
import pathlib
import threading
import time
from typing import Any

from fractalpus.bus import retire as retire_mod
from fractalpus.supervisor.lifecycle import retire_conversation_tree


def _write_card(path: pathlib.Path, cid: str, **extra: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "conversation_id": cid,
        "slot": f"slot-{cid[:8]}",
        "level": "L3",
        "role": "builder",
        "active": True,
        "retired": False,
        **extra,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_retire_conversation_tree_direct_o1_card_stamp(tmp_path: pathlib.Path) -> None:
    """Single-CID non-recursive retire stamps shifts/active/<cid>.json in O(1) without scanning decoys."""
    shifts_dir = tmp_path / ".ops" / "shifts"
    for i in range(150):
        _write_card(shifts_dir / f"decoy-{i:04d}.json", f"decoy-{i:04d}")

    target_cid = "11111111-2222-3333-4444-555555555555"
    target_card = shifts_dir / "active" / f"{target_cid}.json"
    _write_card(target_card, target_cid)

    calls: list[str] = []

    def fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(method)
        if method == "GetConversation":
            return {"conversation": {"annotations": {"title": "Test Lane", "tags": ["l3"]}}}
        return {"ok": True}

    t0 = time.perf_counter()
    res = retire_conversation_tree(
        target_cid,
        archive=True,
        recursive=False,
        repo_root=str(tmp_path),
        call_cs_fn=fake_cs,
    )
    elapsed_s = time.perf_counter() - t0

    assert res["retired"] == target_cid
    assert res["archived"] is True
    assert calls == ["GetConversation", "UpdateConversation"]
    assert str(target_card) in res["cards_updated"]

    stamped = json.loads(target_card.read_text(encoding="utf-8"))
    assert stamped["retired"] is True
    assert stamped["active"] is False
    assert stamped["archived"] is True
    assert stamped["status"] == "retired"
    assert elapsed_s < 1.0, f"O(1) direct retire took {elapsed_s:.3f}s"


def test_amortized_rsi_and_speciation_skip_on_subsequent_retire(
    tmp_path: pathlib.Path,
    monkeypatch: Any,
) -> None:
    """Subsequent retires within the amortization window skip heavy RSI/speciation scans."""
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    cid1 = "aaaaaaaa-1111-2222-3333-444444444444"
    cid2 = "bbbbbbbb-1111-2222-3333-444444444444"
    _write_card(shifts_dir / "active" / f"{cid1}.json", cid1)
    _write_card(shifts_dir / "active" / f"{cid2}.json", cid2)

    rsi_calls: list[str] = []

    class _StubOrgBus:
        def _rsi_on_retire_closeout(self, **kwargs: Any) -> dict[str, Any]:
            rsi_calls.append(str(kwargs.get("ops_dir")))
            return {"ok": True}

        def get_budget_ledger(self, _ops_dir: pathlib.Path) -> Any:
            return None

        def _resolve_retire_card_metadata(self, cid: str, **_kwargs: Any) -> dict[str, Any]:
            return {"conversation_id": cid, "level": "L3", "role": "builder"}

        def _emit_retire_tier_outcome(self, **_kwargs: Any) -> dict[str, Any]:
            return {"ok": True}

    monkeypatch.setattr(retire_mod, "resolve_org_bus", lambda: _StubOrgBus())

    # First call: writes amortization stamps
    res1 = retire_mod._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=[cid1],
        context={"mode": "single_cid", "skip_worktree_cleanup": True},
    )
    assert res1["ok"] is True
    assert res1["retired_count"] == 1
    assert len(rsi_calls) == 1
    assert (ops_dir / ".rsi_retire_amortize.json").is_file()

    # Second call within amortization window: skips heavy RSI and speciation/auto-evolve
    t0 = time.perf_counter()
    res2 = retire_mod._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=[cid2],
        context={"mode": "single_cid", "skip_worktree_cleanup": True},
    )
    elapsed_s = time.perf_counter() - t0

    assert res2["ok"] is True
    assert res2["retired_count"] == 1
    assert res2.get("rsi_amortized_skip") is True
    assert res2["auto_evolve_ran"] is False
    assert res2["speciation_ran"] is False
    assert len(rsi_calls) == 1, "RSI closeout should be amortized on second retire"
    assert elapsed_s < 1.0, f"Amortized post_retire took {elapsed_s:.3f}s"


def test_fast_retire_conversation_keepalive_and_archive(tmp_path: pathlib.Path) -> None:
    """fast_retire_conversation completes over real loopback HTTP keep-alive and archives card."""
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    cid = "cccccccc-1111-2222-3333-444444444444"
    active_card = shifts_dir / "active" / f"{cid}.json"
    _write_card(active_card, cid)

    seen_methods: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            method = self.path.rsplit("/", 1)[-1]
            seen_methods.append(method)
            if method == "GetConversation":
                body = json.dumps(
                    {"conversation": {"annotations": {"title": "Fast Lane", "tags": []}}}
                ).encode("utf-8")
            else:
                body = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = retire_mod.get_keepalive_cs_client(f"127.0.0.1:{port}", "csrf-test")
        t0 = time.perf_counter()
        res = retire_mod.fast_retire_conversation(
            cid,
            archive=True,
            shifts_dir=shifts_dir,
            ops_dir=ops_dir,
            call_cs_fn=client.call,
        )
        elapsed_s = time.perf_counter() - t0
    finally:
        client.close()
        server.shutdown()
        server.server_close()

    assert res["retired"] == cid
    assert res["archived"] is True
    assert seen_methods == ["GetConversation", "UpdateConversation"]
    assert not active_card.exists()
    archived_card = shifts_dir / "archive" / f"{cid}.json"
    assert archived_card.is_file()
    assert elapsed_s < 1.0, f"fast_retire_conversation took {elapsed_s:.3f}s"
