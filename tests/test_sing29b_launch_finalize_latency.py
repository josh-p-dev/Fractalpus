"""Behavioral tests for SING-29B (#9827): single_finalize.py <400ms latency cure."""
from __future__ import annotations

import argparse
import io
import json
import pathlib
import threading
import time
from contextlib import redirect_stdout
from typing import Any

from fractalpus.bus.launch_cells import single_finalize as sf


class _StubPCP:
    VALID_ROLES = ("coordinator", "researcher", "builder", "skeptic")

    @staticmethod
    def normalize_level(level: str) -> str:
        return str(level or "l3").strip().lower()

    @staticmethod
    def mint_shift_card(**kwargs: Any) -> tuple[dict[str, Any], list[pathlib.Path]]:
        out_card = pathlib.Path(kwargs["output_card"])
        out_card.parent.mkdir(parents=True, exist_ok=True)
        card = {
            "conversation_id": kwargs["conversation_id"],
            "level": kwargs["level"],
            "role": kwargs["role"],
            "slot": kwargs["slot"],
        }
        out_card.write_text(json.dumps(card), encoding="utf-8")
        return card, [out_card]


class _FinalizeStubOB:
    def __init__(
        self,
        *,
        hashes_delay_s: float = 0.0,
        receipt_delay_s: float = 0.0,
        spec_delay_s: float = 0.0,
        spec_release_event: threading.Event | None = None,
    ) -> None:
        self.pcp_engine = _StubPCP()
        self.hashes_delay_s = hashes_delay_s
        self.receipt_delay_s = receipt_delay_s
        self.spec_delay_s = spec_delay_s
        self.spec_release_event = spec_release_event
        self.patch_calls: list[tuple[list[pathlib.Path], dict[str, Any]]] = []
        self.manifest_calls: list[dict[str, Any]] = []
        self.retire_calls: list[str] = []
        self.step_events: list[tuple[str, str, float]] = []
        self._lock = threading.Lock()

    def _record_event(self, step: str, phase: str) -> None:
        with self._lock:
            self.step_events.append((step, phase, time.perf_counter()))

    def normalize_task_family(self, epic: str) -> str:
        return "general"

    def _index_shift_card_to_central_dir(
        self,
        card_obj: dict[str, Any],
        written_cards: list[pathlib.Path],
        **kwargs: Any,
    ) -> list[pathlib.Path]:
        return list(written_cards)

    def _render_launch_pcp_hashes(self, **kwargs: Any) -> dict[str, Any]:
        self._record_event("hashes", "start")
        if self.hashes_delay_s > 0:
            time.sleep(self.hashes_delay_s)
        self._record_event("hashes", "end")
        return {"prompt_sha256": "deadbeef" * 8}

    def _emit_launch_routing_receipt(self, **kwargs: Any) -> dict[str, Any]:
        self._record_event("receipt", "start")
        if self.receipt_delay_s > 0:
            time.sleep(self.receipt_delay_s)
        self._record_event("receipt", "end")
        return {"receipt_id": "rdr_sing29b_001", "active_gear": "medium"}

    def _record_launch_specialization(self, **kwargs: Any) -> dict[str, Any]:
        self._record_event("spec", "start")
        if self.spec_release_event is not None:
            self.spec_release_event.wait(timeout=self.spec_delay_s)
        elif self.spec_delay_s > 0:
            time.sleep(self.spec_delay_s)
        self._record_event("spec", "end")
        return {
            "squad_id": "fractalpus-squad",
            "selection_receipt_id": "sel_sing29b_001",
            "specialist_id": "builder",
            "task_family": "general",
        }

    def _patch_written_shift_cards(
        self,
        written_cards: list[pathlib.Path],
        extra: dict[str, Any],
    ) -> None:
        self.patch_calls.append((list(written_cards), dict(extra)))
        updates = {k: v for k, v in extra.items() if v is not None and v != ""}
        for cp in written_cards:
            data = json.loads(cp.read_text(encoding="utf-8"))
            data.update(updates)
            cp.write_text(json.dumps(data), encoding="utf-8")

    def _update_manifest_record_locked(
        self,
        reg_path: pathlib.Path,
        *,
        proj_id: str,
        slot: str,
        rec: dict[str, Any],
        conversation_id: str = "",
        require_match: bool = False,
    ) -> None:
        snapshot = json.loads(json.dumps(rec))
        self.manifest_calls.append(
            {
                "reg_path": reg_path,
                "proj_id": proj_id,
                "slot": slot,
                "rec": snapshot,
                "conversation_id": conversation_id,
                "require_match": require_match,
            }
        )
        reg = {"project_id": proj_id, "conversations": [snapshot]}
        reg_path.write_text(json.dumps(reg), encoding="utf-8")

    def _atomic_write_json(self, path: pathlib.Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def retire_conversation_tree(self, cid: str, **kwargs: Any) -> dict[str, Any]:
        self.retire_calls.append(cid)
        return {"archived": True, "conversation_id": cid}


def _make_inputs(
    tmp_path: pathlib.Path,
    *,
    norm_bus_lvl: str = "l3",
    pcp_level: str = "L3",
    retire_old_cid: str = "",
) -> tuple[argparse.Namespace, dict[str, Any], dict[str, Any], pathlib.Path, pathlib.Path]:
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    reg_path = tmp_path / "manifest.json"
    cid = "00000000-0000-0000-0000-000000009827"
    reg_path.write_text(
        json.dumps({"project_id": "proj-1", "conversations": [{"conversation_id": cid, "slot": "sing29b-slot"}]}),
        encoding="utf-8",
    )
    args = argparse.Namespace(
        slot="sing29b-slot",
        title="SING-29B test",
        brief_file="",
        handoff_file="",
        child_manifest="",
        custom_layer=[],
        pcp_pin=[],
        shifts_dir=str(tmp_path / "shifts"),
        no_central_index=True,
        no_jev=False,
        squad_id="",
        dry_run=False,
        _launch_phase_timings_ms={"headroom_ms": 1.0},
    )
    ctx = {
        "proj_id": "proj-1",
        "out_dir": out_dir,
        "tags": [norm_bus_lvl, "sniper"],
        "norm_bus_lvl": norm_bus_lvl,
        "pcp_level": pcp_level,
        "pcp_role": "builder",
        "pcp_engine_role": "builder",
        "pcp_parent": "human",
        "parent_issue_val": "",
        "epic_val": "9820",
        "raw_issue": "9827",
        "is_no_gh": False,
        "is_sniper": norm_bus_lvl != "l0",
        "sniper_files": ["fractalpus/bus/launch_cells/single_finalize.py"],
        "raw_owned_globs": ["fractalpus/bus/launch_cells/single_finalize.py"],
        "resolved_model": "mock-model",
        "launch_dispatch_policy": {},
        "l0_goal_meta": None,
        "retire_old_cid": retire_old_cid,
        "resolved_cwd": tmp_path,
        "lane_pool_plan": None,
        "worktree_pool_meta": None,
        "sniper_worktree": None,
        "handoff_from_cid": "",
        "handoff_synthesis_summary": {},
        "phase_timings_ms": {"prepare_total_ms": 12.0},
    }
    disp = {
        "cid": cid,
        "used_model": "mock-model",
        "launch_utc": "2027-01-01T00:00:00Z",
        "rec": {
            "status": "launched",
            "slot": "sing29b-slot",
            "conversation_id": cid,
        },
        "brief_text": "# Brief",
        "dispatched_prompt": "# Brief",
        "pre_dispatch_binding": {"phase_timings_ms": {"context_binding_total_ms": 4.0}},
        "pre_effective_overlay": None,
        "pre_auto_overlay_id": "",
        "pre_spec_one": {},
        "phase_timings_ms": {"dispatch_total_ms": 8.0},
    }
    return args, ctx, disp, reg_path, ops_dir


def test_concurrent_finalize_overlaps_steps_and_preserves_schema(tmp_path: pathlib.Path) -> None:
    step_delay_s = 0.16
    ob = _FinalizeStubOB(
        hashes_delay_s=step_delay_s,
        receipt_delay_s=step_delay_s,
        spec_delay_s=step_delay_s,
    )
    args, ctx, disp, reg_path, ops_dir = _make_inputs(tmp_path)

    buf = io.StringIO()
    t0 = time.perf_counter()
    with redirect_stdout(buf):
        rc = sf.finalize_launch_one_lane(
            args,
            ob=ob,
            ctx=ctx,
            disp=disp,
            reg_path=reg_path,
            budget_ops_dir=ops_dir,
        )
    wall_s = time.perf_counter() - t0

    assert rc == 0
    starts = {step: ts for step, phase, ts in ob.step_events if phase == "start"}
    ends = {step: ts for step, phase, ts in ob.step_events if phase == "end"}
    assert set(starts) == {"hashes", "receipt", "spec"}
    assert set(ends) == {"hashes", "receipt", "spec"}
    # Prove true concurrent overlap: all 3 steps start before the first completes.
    assert max(starts.values()) < min(ends.values())
    concurrent_span_s = max(ends.values()) - min(starts.values())
    # 3 * 0.16s = 0.48s serial; concurrent span should stay well below 0.32s.
    assert concurrent_span_s < 0.32, (
        f"Expected concurrent overlap (<0.32s), got span={concurrent_span_s:.3f}s (wall={wall_s:.3f}s)"
    )

    # Single coalesced card patch and manifest update per lane.
    assert len(ob.patch_calls) == 1
    assert len(ob.manifest_calls) == 1

    # Verify schema parity on shift card + manifest record.
    card_data = json.loads((ctx["out_dir"] / "pcp_card.json").read_text(encoding="utf-8"))
    manifest_data = json.loads(reg_path.read_text(encoding="utf-8"))
    manifest_rec = manifest_data["conversations"][0]
    emitted_rec = json.loads(buf.getvalue().strip().splitlines()[-1])

    assert card_data["prompt_sha256"] == "deadbeef" * 8
    assert card_data["routing_receipt_id"] == "rdr_sing29b_001"
    assert card_data["squad_id"] == "fractalpus-squad"
    assert manifest_rec["pcp_card_path"] == str(ctx["out_dir"] / "pcp_card.json")
    assert manifest_rec["squad_id"] == "fractalpus-squad"
    assert manifest_rec["phase_timings_ms"]["finalize"]["specialization_timed_out"] is False
    assert manifest_rec["phase_timings_ms"]["finalize"]["finalize_total_ms"] >= 0.0
    assert manifest_rec["phase_timings_ms"] == emitted_rec["phase_timings_ms"]


def test_stalled_specialization_is_bounded_without_blocking_persistence(
    tmp_path: pathlib.Path,
) -> None:
    release = threading.Event()
    ob = _FinalizeStubOB(
        hashes_delay_s=0.02,
        receipt_delay_s=0.02,
        spec_delay_s=5.0,
        spec_release_event=release,
    )
    args, ctx, disp, reg_path, ops_dir = _make_inputs(tmp_path)

    buf = io.StringIO()
    t0 = time.perf_counter()
    try:
        with redirect_stdout(buf):
            rc = sf.finalize_launch_one_lane(
                args,
                ob=ob,
                ctx=ctx,
                disp=disp,
                reg_path=reg_path,
                budget_ops_dir=ops_dir,
            )
    finally:
        release.set()
    wall_s = time.perf_counter() - t0

    assert rc == 0
    assert wall_s < 2.2, f"Expected timeout bound near {sf.SPECIALIZATION_TIMEOUT_S}s, got {wall_s:.3f}s"

    assert len(ob.patch_calls) == 1
    assert len(ob.manifest_calls) == 1

    card_data = json.loads((ctx["out_dir"] / "pcp_card.json").read_text(encoding="utf-8"))
    manifest_rec = json.loads(reg_path.read_text(encoding="utf-8"))["conversations"][0]

    assert card_data["prompt_sha256"] == "deadbeef" * 8
    assert card_data["routing_receipt_id"] == "rdr_sing29b_001"
    assert manifest_rec["pcp_card_path"] == str(ctx["out_dir"] / "pcp_card.json")
    assert manifest_rec["phase_timings_ms"]["finalize"]["specialization_timed_out"] is True


def test_l0_finalize_coalesces_to_single_card_patch_and_single_manifest_lock(
    tmp_path: pathlib.Path,
) -> None:
    ob = _FinalizeStubOB()
    args, ctx, disp, reg_path, ops_dir = _make_inputs(
        tmp_path,
        norm_bus_lvl="l0",
        pcp_level="L0",
        retire_old_cid="00000000-0000-0000-0000-000000000001",
    )

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = sf.finalize_launch_one_lane(
            args,
            ob=ob,
            ctx=ctx,
            disp=disp,
            reg_path=reg_path,
            budget_ops_dir=ops_dir,
        )

    assert rc == 0
    assert ob.retire_calls == ["00000000-0000-0000-0000-000000000001"]
    assert len(ob.patch_calls) == 1
    assert len(ob.manifest_calls) == 1

    card_data = json.loads((ctx["out_dir"] / "pcp_card.json").read_text(encoding="utf-8"))
    manifest_rec = json.loads(reg_path.read_text(encoding="utf-8"))["conversations"][0]

    expected_rcpt_path = str(ctx["out_dir"] / "L0StartupReceipt.json")
    assert card_data["l0_startup_receipt_path"] == expected_rcpt_path
    assert card_data["prompt_sha256"] == "deadbeef" * 8
    assert card_data["routing_receipt_id"] == "rdr_sing29b_001"
    assert card_data["squad_id"] == "fractalpus-squad"
    assert manifest_rec["l0_startup_receipt_path"] == expected_rcpt_path
    assert manifest_rec["retired_previous_l0"]["ok"] is True
    assert manifest_rec["pcp_card_path"] == str(ctx["out_dir"] / "pcp_card.json")
    assert manifest_rec["phase_timings_ms"]["finalize"]["finalize_total_ms"] >= 0.0
