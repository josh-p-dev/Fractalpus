"""Behavioral tests for Gen-3 Track C1 Bus Cutover (Issue #3947 / Epic #3921)."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.bus import daemon as daemon_mod
from fractalpus.bus import fast_spawn as fast_spawn_mod
from fractalpus.bus import launch as launch_mod
from fractalpus.bus import retire as retire_mod
from fractalpus.context_membrane import cone_context as cone_context_mod


# ---------------------------------------------------------------------------
# 1. Live cone-context in pre-dispatch (_bind_pre_dispatch_context)
# ---------------------------------------------------------------------------


def test_bind_pre_dispatch_injects_real_cone_context(tmp_path: Path) -> None:
    """Real files in tmp_path + owned_globs inject a bounded Merkle-fresh section."""
    src = tmp_path / "pkg"
    src.mkdir()
    target = src / "alpha.py"
    target.write_text(
        "def compute_total(items: list[int]) -> int:\n"
        "    \"\"\"Sum items deterministically.\"\"\"\n"
        "    return sum(items)\n",
        encoding="utf-8",
    )
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    ob = SimpleNamespace(pcp_engine=None)
    prompt, meta, _ov, _ov_id = launch_mod._bind_pre_dispatch_context(
        ob,
        prompt_text="Implement feature in alpha.py",
        slot="lane_alpha",
        level="L2",
        role="builder",
        norm_bus_lvl="l2",
        task_family="bus_cutover",
        tags=["l2", "builder"],
        title="Alpha task",
        owned_globs=["pkg/alpha.py"],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
        no_auto_overlay=True,
    )

    assert "### Cone Context (Merkle-Fresh)" in prompt
    assert meta.get("cone_context_status") in ("ready", "partial")
    byte_count = meta.get("cone_context_bytes")
    assert isinstance(byte_count, int)
    assert 0 < byte_count <= 1024
    assert isinstance(meta.get("cone_context_merkle_root"), str)
    assert len(meta["cone_context_merkle_root"]) > 0

    section_body = prompt.split("### Cone Context (Merkle-Fresh)\n", 1)[1].split("\n### ", 1)[0]
    assert len(section_body.encode("utf-8")) <= 1024


def test_bind_pre_dispatch_skips_cone_context_when_owned_globs_empty(tmp_path: Path) -> None:
    """Empty owned_globs cleanly skips cone_context injection without crashing."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    ob = SimpleNamespace(pcp_engine=None)

    prompt, meta, _ov, _ov_id = launch_mod._bind_pre_dispatch_context(
        ob,
        prompt_text="Coordinator brief with no file globs",
        slot="coord_slot",
        level="L1",
        role="lead",
        norm_bus_lvl="l1",
        task_family="coord",
        tags=["l1"],
        title="Coord",
        owned_globs=[],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
        no_auto_overlay=True,
    )

    assert "Cone Context" not in prompt
    assert "cone_context_status" not in meta
    assert "cone_context_bytes" not in meta
    assert "cone_context_merkle_root" not in meta


def test_bind_pre_dispatch_cone_context_exception_fails_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If build_cone_context raises, pre-dispatch fails open and still returns prompt."""
    (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("cone_context exploded")

    monkeypatch.setattr(cone_context_mod, "build_cone_context", _boom)

    ob = SimpleNamespace(pcp_engine=None)
    prompt, meta, _ov, _ov_id = launch_mod._bind_pre_dispatch_context(
        ob,
        prompt_text="Base task prompt",
        slot="lane_boom",
        level="L2",
        role="builder",
        norm_bus_lvl="l2",
        task_family="cutover",
        tags=["l2"],
        title="Boom",
        owned_globs=["mod.py"],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
        no_auto_overlay=True,
    )

    assert "Base task prompt" in prompt
    assert "Cone Context" not in prompt
    assert "cone_context_status" not in meta


# ---------------------------------------------------------------------------
# 2. Bounded --handoff-from-cid timeout
# ---------------------------------------------------------------------------


def test_resolve_handoff_timeout_defaults_env_and_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_HANDOFF_TIMEOUT_S", raising=False)
    default_t = launch_mod._resolve_handoff_timeout_s()
    assert 0.0 < default_t <= 15.0

    monkeypatch.setenv("FRACTALPUS_HANDOFF_TIMEOUT_S", "4.25")
    assert launch_mod._resolve_handoff_timeout_s() == pytest.approx(4.25)

    assert launch_mod._resolve_handoff_timeout_s(0.3) == pytest.approx(0.3)


def test_handoff_from_cid_timeout_writes_fallback_and_returns_promptly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hanging synthesis returns quickly with timeout_fallback and fallback artifacts."""
    release = threading.Event()

    def _hang(*args: Any, **kwargs: Any) -> dict[str, Any]:
        release.wait(timeout=10.0)
        return {"ok": True, "source": "unexpected"}

    monkeypatch.setattr(launch_mod, "_synthesize_handoff_from_cid_inner", _hang)

    out_dir = tmp_path / "handoff_timeout"
    t0 = time.monotonic()
    try:
        res = launch_mod.synthesize_and_attach_handoff_from_cid(
            "cid-outgoing-timeout-001",
            out_dir=out_dir,
            timeout_s=0.15,
        )
        elapsed = time.monotonic() - t0
    finally:
        release.set()

    assert elapsed < 2.0
    assert res["ok"] is True
    assert res["timed_out"] is True
    assert res["source"] == "timeout_fallback"

    md_path = out_dir / "SHIFT_HANDOFF.md"
    json_path = out_dir / "SHIFT_HANDOFF.json"
    assert md_path.is_file()
    assert json_path.is_file()
    assert "cid-outgoing-timeout-001" in md_path.read_text(encoding="utf-8")
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["outgoing_cid"] == "cid-outgoing-timeout-001"
    assert payload["source"] == "timeout_fallback"
    assert payload["timed_out"] is True


def test_handoff_from_cid_error_writes_error_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raising synthesis falls back cleanly with source='error_fallback'."""

    def _fail(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise ValueError("corrupt transcript")

    monkeypatch.setattr(launch_mod, "_synthesize_handoff_from_cid_inner", _fail)

    out_dir = tmp_path / "handoff_error"
    res = launch_mod.synthesize_and_attach_handoff_from_cid(
        "cid-outgoing-err-002",
        out_dir=out_dir,
        timeout_s=1.0,
    )

    assert res["ok"] is True
    assert res["source"] == "error_fallback"
    assert "cid-outgoing-err-002" in (out_dir / "SHIFT_HANDOFF.md").read_text(encoding="utf-8")
    payload = json.loads((out_dir / "SHIFT_HANDOFF.json").read_text(encoding="utf-8"))
    assert payload["outgoing_cid"] == "cid-outgoing-err-002"
    assert payload["source"] == "error_fallback"


# ---------------------------------------------------------------------------
# 3. Multi-entry bus launch --manifest hang regression & budget_lock
# ---------------------------------------------------------------------------


def _make_fake_org_bus_for_batch(
    spec_path: Path,
    *,
    on_reserve: Any = None,
    on_finalize: Any = None,
) -> tuple[SimpleNamespace, dict[str, Any]]:
    state: dict[str, Any] = {
        "reservations": {},
        "removed_tokens": [],
        "committed": [],
        "finalized": [],
        "token_seq": 0,
    }
    state_lock = threading.Lock()

    def _read_manifest() -> dict[str, Any]:
        return json.loads(spec_path.read_text(encoding="utf-8"))

    def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def _make_reservation_record(
        *,
        slot: str,
        owned_globs: list[str],
        ticket_issue: str,
        level: str,
        parent_conversation_id: str,
        parent_issue: str,
        output_dir: str,
        done_sentinel: str,
        now: Any,
        base_entry: dict[str, Any],
    ) -> dict[str, Any]:
        with state_lock:
            state["token_seq"] += 1
            tok = f"tok-{slot}-{state['token_seq']}"
            rec = dict(base_entry)
            rec["slot"] = slot
            rec["status"] = "reserving"
            rec["reservation_token"] = tok
            rec["owned_globs"] = owned_globs
            rec["output_dir"] = output_dir
            rec["done_sentinel"] = done_sentinel
            state["reservations"][tok] = rec
            return rec

    def _strip_reservation_metadata(entry: dict[str, Any]) -> dict[str, Any]:
        out = dict(entry)
        out.pop("reservation_token", None)
        return out

    def _commit_reservation_record_locked(
        path: Path,
        *,
        proj_id: str,
        slot: str,
        reservation_token: str,
        rec: dict[str, Any],
    ) -> None:
        with state_lock:
            state["committed"].append((slot, reservation_token, dict(rec)))
            manifest = _read_manifest()
            convs = manifest.get("conversations", [])
            for i, c in enumerate(convs):
                if isinstance(c, dict) and c.get("reservation_token") == reservation_token:
                    convs[i] = dict(rec)
                    break
            manifest["conversations"] = convs
            _atomic_write_json(path, manifest)

    def _remove_reservation_by_token_locked(path: Path, tok: str) -> None:
        with state_lock:
            state["removed_tokens"].append(tok)
            manifest = _read_manifest()
            convs = [
                c for c in manifest.get("conversations", [])
                if not (isinstance(c, dict) and c.get("reservation_token") == tok)
            ]
            manifest["conversations"] = convs
            _atomic_write_json(path, manifest)

    def _budget_reserve_launch(slot: str, *, ops_runtime_dir: Any, ledger: Any) -> tuple[Any, Any]:
        if callable(on_reserve):
            on_reserve(slot)
        return ledger, SimpleNamespace(reservation_id=f"res-{slot}")

    def _budget_finalize_launch(ledger: Any, handle: Any, *, ok: bool, reason: str = "") -> None:
        with state_lock:
            state["finalized"].append((getattr(handle, "reservation_id", ""), ok, reason))
        if callable(on_finalize):
            on_finalize(handle, ok, reason)

    ob = SimpleNamespace(
        DEFAULT_PROJECT_ID="proj-test",
        _validate_launch_manifest_schema=lambda _manifest: None,
        resolve_project_id=lambda explicit="", manifest=None, cwd=None: explicit or "proj-test",
        _safe_list=lambda val: list(val) if isinstance(val, list) else [],
        _prune_expired_reservations=lambda convs, now=None: list(convs),
        _scan_manifest_entries=lambda convs, target_slot="", force_relaunch=False: (
            [],
            [],
            [
                i
                for i, c in enumerate(convs)
                if isinstance(c, dict) and (not target_slot or c.get("slot") == target_slot)
            ],
        ),
        normalize_owned_glob=lambda g: str(g).replace("\\", "/").lstrip("./"),
        _infer_level_and_role=lambda slot="", tags=None, title="": ("L2", "builder"),
        normalize_bus_level=lambda lvl: str(lvl or "l2").strip().lower(),
        _format_level_display=lambda lvl: str(lvl or "l2").strip().upper(),
        normalize_composable_role=lambda r: str(r or "builder").strip().lower(),
        _map_role_for_pcp_engine=lambda r: str(r or "builder").strip().lower(),
        _validate_reservation_conflicts=lambda *args, **kwargs: None,
        evaluate_manifest_topology=lambda *args, **kwargs: [],
        _validate_and_resolve_output_dir=lambda out, slot="", repo_root=None, shifts_dir="", raw_done_sentinel="": (
            Path(out),
            str(Path(out) / "DONE.json"),
        ),
        _enforce_gh_issue_binding=lambda **kwargs: None,
        _enforce_peer_swarm_fairness=lambda **kwargs: None,
        _format_capability_hints_header=lambda *args, **kwargs: "",
        _enrich_brief_with_rsi=lambda **kwargs: kwargs["brief_text"],
        _resolve_env_parent_cid=lambda: "",
        _manifest_file_lock=lambda _path: nullcontext(),
        _atomic_write_json=_atomic_write_json,
        _make_reservation_record=_make_reservation_record,
        _strip_reservation_metadata=_strip_reservation_metadata,
        _commit_reservation_record_locked=_commit_reservation_record_locked,
        _remove_reservation_by_token_locked=_remove_reservation_by_token_locked,
        _plan_manifest_launch_order_with_auction=lambda lanes, **kwargs: (lanes, []),
        _apply_voi_scout_allocation=lambda *args, **kwargs: None,
        _make_stigmergic_bridge=lambda *args, **kwargs: None,
        _is_budget_or_leakage_error=lambda exc: False,
        _record_launch_specialization=lambda **kwargs: {},
        normalize_task_family=lambda raw: str(raw or "general"),
        get_budget_ledger=lambda ops_dir: None,
        budget_reserve_launch=_budget_reserve_launch,
        budget_finalize_launch=_budget_finalize_launch,
        route_model_for_role=lambda level, role, explicit="", **kwargs: explicit or "gemini-helium-high",
        get_last_dispatch_policy=lambda: None,
        _render_launch_pcp_hashes=lambda **kwargs: {},
        _emit_launch_routing_receipt=lambda **kwargs: {},
        _patch_written_shift_cards=lambda written_cards, card_extra: None,
        _update_manifest_record_locked=lambda *args, **kwargs: None,
        _safe_dict=lambda val: val if isinstance(val, dict) else {},
        _index_shift_card_to_central_dir=lambda card_obj, written_cards, **kwargs: written_cards,
        _resolve_auto_specialist_overlay=lambda **kwargs: (None, ""),
        pcp_engine=SimpleNamespace(
            VALID_ROLES=("coordinator", "researcher", "builder", "skeptic"),
            normalize_level=lambda lvl: str(lvl or "l2").strip().lower(),
            mint_shift_card=lambda **kwargs: ({}, []),
        ),
    )
    return ob, state


def test_resolve_batch_launch_timeout_honors_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_BATCH_LAUNCH_TIMEOUT_S", raising=False)
    assert launch_mod._resolve_batch_launch_timeout_s() == pytest.approx(120.0)

    monkeypatch.setenv("FRACTALPUS_BATCH_LAUNCH_TIMEOUT_S", "7.5")
    assert launch_mod._resolve_batch_launch_timeout_s() == pytest.approx(7.5)

    # Sub-second env values clamp safely to 1.0s
    monkeypatch.setenv("FRACTALPUS_BATCH_LAUNCH_TIMEOUT_S", "0.25")
    assert launch_mod._resolve_batch_launch_timeout_s() == pytest.approx(1.0)


def test_cmd_launch_hung_lane_times_out_and_releases_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a 2-lane manifest, one hung lane times out cleanly while the other launches."""
    brief_fast = tmp_path / "fast.md"
    brief_fast.write_text("Fast lane brief\n", encoding="utf-8")
    brief_hung = tmp_path / "hung.md"
    brief_hung.write_text("Hung lane brief\n", encoding="utf-8")

    spec_path = tmp_path / "MANIFEST_TEST.json"
    spec_path.write_text(
        json.dumps(
            {
                "repo_root": str(tmp_path),
                "conversations": [
                    {
                        "slot": "fast_lane",
                        "title": "Fast Lane",
                        "level": "L2",
                        "role": "builder",
                        "brief_file": str(brief_fast),
                        "output_dir": str(tmp_path / "out_fast"),
                        "owned_globs": ["src/fast.py"],
                        "no_gh_issue": True,
                    },
                    {
                        "slot": "hung_lane",
                        "title": "Hung Lane",
                        "level": "L2",
                        "role": "builder",
                        "brief_file": str(brief_hung),
                        "output_dir": str(tmp_path / "out_hung"),
                        "owned_globs": ["src/hung.py"],
                        "no_gh_issue": True,
                    },
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    ob, state = _make_fake_org_bus_for_batch(spec_path)
    release_hung = threading.Event()

    def _fake_dispatch(_ob: Any, _plan: Any, *, cold_start_card: Any = None, **kwargs: Any):
        slot = str((cold_start_card or {}).get("slot") or "")
        if slot == "hung_lane":
            release_hung.wait(timeout=10.0)
            return {"id": "cid-should-not-complete"}, "gemini-helium-high"
        return {"id": "cid-fast-001"}, "gemini-helium-high"

    monkeypatch.setenv("FRACTALPUS_BATCH_LAUNCH_TIMEOUT_S", "0.25")
    monkeypatch.setattr(launch_mod, "_dispatch_lane", _fake_dispatch)
    monkeypatch.setattr(launch_mod, "_enforce_plan_contract_gate", lambda **kwargs: None)
    monkeypatch.setattr(launch_mod, "_enforce_prelaunch_disk_guard", lambda *a, **kw: (True, {}))
    monkeypatch.setattr(launch_mod, "_run_preflight_architect_cones", lambda *a, **kw: None)
    monkeypatch.setattr(launch_mod, "_bind_pre_dispatch_context", lambda _ob, **kw: (kw["prompt_text"], {}, None, ""))

    args = argparse.Namespace(
        manifest=str(spec_path),
        registry_out="",
        slot="",
        project_id="proj-test",
        repo_root=str(tmp_path),
        shifts_dir=str(tmp_path / ".ops" / "shifts"),
        no_central_index=True,
        parent_cid="",
        allow_unverified_parent=True,
        force_relaunch=False,
        no_gh_issue=True,
        allow_peer_takeover=False,
        allow_glob_overlap=True,
        strict_topology=False,
        no_jev=True,
        no_auto_overlay=True,
        disk_warn_gb=None,
        disk_block_gb=None,
        ignore_disk_guard=True,
        no_worktree_pool=True,
        wave_id="wave-hang-test",
        plan_contract=None,
        red_handoff=False,
    )

    t0 = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="hung_lane"):
            launch_mod.cmd_launch(args, org_bus_mod=ob)
        elapsed = time.monotonic() - t0
    finally:
        release_hung.set()

    # FRACTALPUS_BATCH_LAUNCH_TIMEOUT_S clamps to >= 1.0s; must return well before 10s hang.
    assert elapsed < 5.0
    assert len(state["removed_tokens"]) == 1
    assert any("hung_lane" in tok for tok in state["removed_tokens"])

    final_manifest = json.loads(spec_path.read_text(encoding="utf-8"))
    convs = final_manifest["conversations"]
    assert all(c.get("status") != "reserving" for c in convs if isinstance(c, dict))
    launched_slots = [c.get("slot") for c in convs if isinstance(c, dict) and c.get("status") == "launched"]
    assert launched_slots == ["fast_lane"]


def test_cmd_launch_serializes_budget_reserve_and_finalize_with_budget_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent lanes never overlap inside budget_reserve_launch / budget_finalize_launch."""
    convs_spec = []
    for i in range(4):
        bf = tmp_path / f"lane_{i}.md"
        bf.write_text(f"Brief {i}\n", encoding="utf-8")
        convs_spec.append(
            {
                "slot": f"lane_{i}",
                "title": f"Lane {i}",
                "level": "L2",
                "role": "builder",
                "brief_file": str(bf),
                "output_dir": str(tmp_path / f"out_{i}"),
                "owned_globs": [f"src/mod_{i}.py"],
                "no_gh_issue": True,
            }
        )

    spec_path = tmp_path / "MANIFEST_LOCK.json"
    spec_path.write_text(
        json.dumps({"repo_root": str(tmp_path), "conversations": convs_spec}, indent=2),
        encoding="utf-8",
    )

    counter_lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0

    def _enter_critical() -> None:
        nonlocal in_flight, max_in_flight
        with counter_lock:
            in_flight += 1
            if in_flight > max_in_flight:
                max_in_flight = in_flight
        time.sleep(0.03)
        with counter_lock:
            in_flight -= 1

    ob, state = _make_fake_org_bus_for_batch(
        spec_path,
        on_reserve=lambda _slot: _enter_critical(),
        on_finalize=lambda _h, _ok, _r: _enter_critical(),
    )

    def _fake_dispatch(_ob: Any, _plan: Any, *, cold_start_card: Any = None, **kwargs: Any):
        slot = str((cold_start_card or {}).get("slot") or "")
        # Force one lane to fail pre-create so budget_finalize_launch is also exercised.
        if slot == "lane_2":
            raise RuntimeError("boom pre-create")
        return {"id": f"cid-{slot}"}, "gemini-helium-high"

    monkeypatch.setenv("FRACTALPUS_BATCH_LAUNCH_TIMEOUT_S", "5.0")
    monkeypatch.setattr(launch_mod, "_dispatch_lane", _fake_dispatch)
    monkeypatch.setattr(launch_mod, "_enforce_plan_contract_gate", lambda **kwargs: None)
    monkeypatch.setattr(launch_mod, "_enforce_prelaunch_disk_guard", lambda *a, **kw: (True, {}))
    monkeypatch.setattr(launch_mod, "_run_preflight_architect_cones", lambda *a, **kw: None)
    monkeypatch.setattr(launch_mod, "_bind_pre_dispatch_context", lambda _ob, **kw: (kw["prompt_text"], {}, None, ""))

    args = argparse.Namespace(
        manifest=str(spec_path),
        registry_out="",
        slot="",
        project_id="proj-test",
        repo_root=str(tmp_path),
        shifts_dir=str(tmp_path / ".ops" / "shifts"),
        no_central_index=True,
        parent_cid="",
        allow_unverified_parent=True,
        force_relaunch=False,
        no_gh_issue=True,
        allow_peer_takeover=False,
        allow_glob_overlap=True,
        strict_topology=False,
        no_jev=True,
        no_auto_overlay=True,
        disk_warn_gb=None,
        disk_block_gb=None,
        ignore_disk_guard=True,
        no_worktree_pool=True,
        wave_id="wave-lock-test",
        plan_contract=None,
        red_handoff=False,
    )

    with pytest.raises(RuntimeError, match="boom pre-create"):
        launch_mod.cmd_launch(args, org_bus_mod=ob)

    assert max_in_flight == 1
    assert any(item[0] == "res-lane_2" and item[1] is False for item in state["finalized"])


# ---------------------------------------------------------------------------
# 4. fast-spawn default-on + opt-out + fail-open
# ---------------------------------------------------------------------------


def test_is_fast_spawn_enabled_defaults_and_opt_outs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_FAST_SPAWN", raising=False)
    assert fast_spawn_mod.is_fast_spawn_enabled() is True
    assert fast_spawn_mod.is_fast_spawn_enabled(SimpleNamespace(no_fast_spawn=True)) is False
    assert fast_spawn_mod.is_fast_spawn_enabled(SimpleNamespace(fast_spawn=False)) is False

    for false_val in ("0", "false", "no", "off", "FALSE", " Off "):
        assert fast_spawn_mod.is_fast_spawn_enabled(env={"FRACTALPUS_FAST_SPAWN": false_val}) is False


def test_fast_spawn_falls_back_to_local_pool_when_daemon_absent_or_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warm_slot = SimpleNamespace(
        conversation_id="cid-local-pool-1",
        worktree_path=str(tmp_path / "wt1"),
        worktree_pool_hit=True,
        session_shell_hit=True,
    )

    class _FakePool:
        def claim_warm_slot(self, *, slot_name: str, branch_name: str | None = None):
            return warm_slot

    eq = fast_spawn_mod.AsyncEnrichmentQueue(name="test-eq")
    try:
        # Case A: daemon absent
        receipt_a = fast_spawn_mod.fast_spawn(
            slot="slot_a",
            repo_root=tmp_path,
            use_daemon=True,
            state_path=tmp_path / "missing_daemon.json",
            pool=_FakePool(),
            enrichment_queue=eq,
            enrichment_callbacks=[],
        )
        assert receipt_a.daemon_hit is False
        assert receipt_a.conversation_id == "cid-local-pool-1"
        assert receipt_a.worktree_pool_hit is True

        # Case B: daemon alive check/request raises
        monkeypatch.setattr(daemon_mod, "is_daemon_alive", lambda **kw: True)
        monkeypatch.setattr(
            daemon_mod,
            "send_daemon_request",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("daemon boom")),
        )
        receipt_b = fast_spawn_mod.fast_spawn(
            slot="slot_b",
            repo_root=tmp_path,
            use_daemon=True,
            pool=_FakePool(),
            enrichment_queue=eq,
            enrichment_callbacks=[],
        )
        assert receipt_b.daemon_hit is False
        assert receipt_b.conversation_id == "cid-local-pool-1"
    finally:
        eq.stop(drain=True)


def test_send_daemon_request_fast_fails_and_unlinks_stale_dead_pid(tmp_path: Path) -> None:
    state_file = tmp_path / "bus_daemon.json"
    state_file.write_text(
        json.dumps({"pid": 99999999, "host": "127.0.0.1", "port": 54321, "nonce": "abc"}),
        encoding="utf-8",
    )
    resp = daemon_mod.send_daemon_request("ping", state_path=state_file)
    assert resp == {"ok": False, "error": "daemon_not_running"}
    assert not state_file.exists()


def test_enrich_shift_card_telemetry_writes_under_shifts_active(tmp_path: Path) -> None:
    res = fast_spawn_mod._enrich_shift_card_telemetry(
        {
            "repo_root": str(tmp_path),
            "conversation_id": "cid-tel-42",
            "slot": "slot_tel",
            "title": "Telemetry Test",
            "worktree_path": str(tmp_path / "wt"),
        }
    )
    assert res["ok"] is True
    assert res["written"] is True
    expected = tmp_path / ".ops" / "shifts" / "active" / "cid-tel-42.fast_spawn.json"
    assert expected.is_file()
    data = json.loads(expected.read_text(encoding="utf-8"))
    assert data["conversation_id"] == "cid-tel-42"
    assert data["fast_spawn"] is True


def test_launch_cli_parser_accepts_no_fast_spawn_and_fast_spawn() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    fake_ob = SimpleNamespace(COMPOSABLE_ROLES=("builder", "lead"))
    launch_mod.register_launch_commands(sub, org_bus_mod=fake_ob)

    ns_no = parser.parse_args(
        ["launch-one", "--slot", "s1", "--title", "t1", "--brief-file", "b.md", "--no-fast-spawn"]
    )
    assert ns_no.no_fast_spawn is True

    ns_yes = parser.parse_args(
        ["launch-one", "--slot", "s1", "--title", "t1", "--brief-file", "b.md", "--fast-spawn"]
    )
    assert ns_yes.fast_spawn is True


# ---------------------------------------------------------------------------
# 5. shifts/active/ -> shifts/archive/ self-cleaning lease cutover
# ---------------------------------------------------------------------------


def test_write_cold_start_shift_card_writes_to_active_without_double_nesting(
    tmp_path: Path,
) -> None:
    ob = SimpleNamespace(pcp_engine=None)

    # Standard shifts_dir -> <shifts_dir>/active/<cid>.json
    shifts_dir = tmp_path / "shifts"
    written = launch_mod._write_cold_start_shift_card(
        ob,
        conversation_id="cid-card-1",
        level="L2",
        role="builder",
        slot="slot_1",
        title="Card 1",
        workspace_root=tmp_path,
        shifts_dir=str(shifts_dir),
        no_central_index=True,
    )
    expected = shifts_dir / "active" / "cid-card-1.json"
    assert expected in written
    assert expected.is_file()

    # Already ending in /active -> NO active/active nesting
    active_dir = tmp_path / "custom" / "active"
    written_active = launch_mod._write_cold_start_shift_card(
        ob,
        conversation_id="cid-card-2",
        level="L2",
        role="builder",
        slot="slot_2",
        title="Card 2",
        workspace_root=tmp_path,
        shifts_dir=str(active_dir),
        no_central_index=True,
    )
    expected_no_nest = active_dir / "cid-card-2.json"
    assert expected_no_nest in written_active
    assert expected_no_nest.is_file()
    assert not (active_dir / "active" / "cid-card-2.json").exists()


def test_retire_archive_retired_card_files_handles_active_and_legacy_root(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    active_dir = shifts_dir / "active"
    active_dir.mkdir(parents=True)

    active_card = active_dir / "cid-active.json"
    active_card.write_text(
        json.dumps({"conversation_id": "cid-active", "status": "active", "active": True}),
        encoding="utf-8",
    )
    legacy_card = shifts_dir / "cid-legacy.json"
    legacy_card.write_text(
        json.dumps({"conversation_id": "cid-legacy", "status": "active", "active": True}),
        encoding="utf-8",
    )

    moved = retire_mod._archive_retired_card_files(
        shifts_dir,
        ["cid-active", "cid-legacy"],
        ops_dir=ops_dir,
    )
    assert len(moved) == 2

    assert not active_card.exists()
    assert not legacy_card.exists()

    for cid in ("cid-active", "cid-legacy"):
        archived = shifts_dir / "archive" / f"{cid}.json"
        assert archived.is_file()
        data = json.loads(archived.read_text(encoding="utf-8"))
        assert data["retired"] is True
        assert data["active"] is False
        assert data["status"] == "retired"


def test_retire_merge_active_shift_cards_map_prefers_active_over_legacy_root(
    tmp_path: Path,
) -> None:
    shifts_dir = tmp_path / "shifts"
    active_dir = shifts_dir / "active"
    active_dir.mkdir(parents=True)

    (active_dir / "cid-shared.json").write_text(
        json.dumps({"conversation_id": "cid-shared", "title": "Fresh Active", "status": "active"}),
        encoding="utf-8",
    )
    (active_dir / "cid-only-active.json").write_text(
        json.dumps({"conversation_id": "cid-only-active", "title": "Active Only", "status": "active"}),
        encoding="utf-8",
    )

    base_legacy = {
        "cid-shared": {"conversation_id": "cid-shared", "title": "Stale Legacy", "status": "active"},
        "cid-only-legacy": {"conversation_id": "cid-only-legacy", "title": "Legacy Only", "status": "active"},
    }

    merged = retire_mod._merge_active_shift_cards_map(shifts_dir, base_legacy)
    assert merged["cid-shared"]["title"] == "Fresh Active"
    assert merged["cid-only-active"]["title"] == "Active Only"
    assert merged["cid-only-legacy"]["title"] == "Legacy Only"


# ---------------------------------------------------------------------------
# 6. Preflight architect cones glob filtering & bounded timeout
# ---------------------------------------------------------------------------


def test_filter_preflight_cone_globs_prunes_noise_and_overbroad_recursive() -> None:
    kept, pruned = launch_mod._filter_preflight_cone_globs(
        [
            "src/real_mod.py",
            "fractalpus/bus/**/*.py",
            "**",
            "**/*",
            "*/**",
            ".ops/**",
            ".worktrees/**",
            ".git/**",
            "node_modules/**",
            "__pycache__/**",
            ".venv/**",
        ]
    )
    assert kept == ["src/real_mod.py", "fractalpus/bus/**/*.py"]
    for bad in (
        "**",
        "**/*",
        "*/**",
        ".ops/**",
        ".worktrees/**",
        ".git/**",
        "node_modules/**",
        "__pycache__/**",
        ".venv/**",
    ):
        assert bad in pruned


def test_run_preflight_architect_cones_skips_noise_only_lanes_quickly(tmp_path: Path) -> None:
    lanes = [
        {"entry": {"slot": "lane_a", "owned_globs": [".ops/**", ".worktrees/**", "**"]}},
        {"entry": {"slot": "lane_b", "owned_globs": [".git/**", "node_modules/**", "__pycache__/**", ".venv/**"]}},
    ]
    t0 = time.monotonic()
    res = launch_mod._run_preflight_architect_cones(tmp_path, lanes)
    elapsed = time.monotonic() - t0
    assert res is None
    assert elapsed < 5.0


def test_run_preflight_architect_cones_timeout_fails_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.architect.ast_conflict_cones as cones_mod

    release = threading.Event()

    def _hang_cones(*args: Any, **kwargs: Any) -> Any:
        release.wait(timeout=10.0)
        return SimpleNamespace(safe_for_parallel_dispatch=True)

    monkeypatch.setenv("FRACTALPUS_PREFLIGHT_CONES_TIMEOUT_S", "0.2")
    monkeypatch.setattr(cones_mod, "analyze_conflict_cones", _hang_cones)

    lanes = [
        {"entry": {"slot": "lane_1", "owned_globs": ["src/a.py"]}},
        {"entry": {"slot": "lane_2", "owned_globs": ["src/b.py"]}},
    ]

    t0 = time.monotonic()
    try:
        res = launch_mod._run_preflight_architect_cones(tmp_path, lanes)
        elapsed = time.monotonic() - t0
    finally:
        release.set()

    assert res is None
    assert elapsed < 2.0
