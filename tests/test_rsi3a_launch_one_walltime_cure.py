"""Behavioral tests for RSI-3A (#9668): launch-one wall-time cure and phase_timings_ms."""
from __future__ import annotations

import argparse
import io
import json
import pathlib
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import fractalpus.bus.launch as bus_launch
from fractalpus.bus.launch_cells import context_binding as cb
from fractalpus.bus.launch_cells import launch_facade as _lf
from fractalpus.bus.launch_cells import single_finalize as sf
from fractalpus.bus.launch_cells import single_prepare as sp
from fractalpus.runtime.host_smoothness_governor import HeadroomSnapshot


def _make_stub_ob(*, track_getattr: list[str] | None = None) -> SimpleNamespace:
    class _StubPCP:
        VALID_ROLES = ("coordinator", "researcher", "builder", "skeptic")

        @staticmethod
        def normalize_level(level: str) -> str:
            return str(level or "l3").strip().lower()

        @staticmethod
        def resolve_shifts_dir(*, ws_root=None, explicit_shifts_dir=None):
            return pathlib.Path(explicit_shifts_dir) if explicit_shifts_dir else pathlib.Path(ws_root or ".") / ".ops" / "shifts"

        @staticmethod
        def mint_shift_card(**kwargs):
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

    class _TrackedOB:
        def __init__(self) -> None:
            self.pcp_engine = _StubPCP()
            self.calls: list[str] = []

        def __getattr__(self, name: str):
            if track_getattr is not None:
                track_getattr.append(name)
            raise AttributeError(name)

        def _infer_level_and_role(self, *, slot="", tags=(), title=""):
            return "L3", "builder"

        def normalize_bus_level(self, level: str) -> str:
            return str(level or "l3").strip().lower()

        def _format_level_display(self, level: str) -> str:
            return str(level or "l3").upper()

        def normalize_composable_role(self, role: str) -> str:
            return str(role or "builder").strip().lower()

        def _map_role_for_pcp_engine(self, role: str) -> str:
            return str(role or "builder").strip().lower()

        def resolve_project_id(self, explicit="", *, cwd=None) -> str:
            return explicit or "test-proj"

        def _validate_and_resolve_output_dir(self, out_dir="", *, slot="", repo_root=None, shifts_dir=""):
            p = pathlib.Path(out_dir)
            return p, str(p / "DONE.json")

        def normalize_owned_glob(self, g: str) -> str:
            return str(g).replace("\\", "/")

        def validate_sniper_scope(self, files, *, cwd=None):
            return list(files)

        def _validate_explicit_parent_cid(self, cid, *, shifts_dir=None, allow_unverified=False):
            return True, ""

        def _resolve_env_parent_cid(self) -> str:
            return "human"

        def _enforce_gh_issue_binding(self, **kwargs) -> None:
            self.calls.append("gh_binding")

        def _enforce_peer_swarm_fairness(self, **kwargs) -> None:
            self.calls.append("peer_fairness")

        def build_dry_role_prompt(self, brief_text, *, level="", role="") -> str:
            return f"[{level}:{role}]\n{brief_text}"

        def format_scars_for_launch(self, repo_root, *, owned_globs=(), tags=()) -> str:
            return ""

        def _enrich_brief_with_rsi(self, **kwargs) -> str:
            return kwargs["brief_text"]

        def normalize_task_family(self, epic: str) -> str:
            return "general"

        def _index_shift_card_to_central_dir(self, card_obj, written_cards, **kwargs):
            return list(written_cards)

        def _patch_written_shift_cards(self, written_cards, extra) -> None:
            pass

        def _update_manifest_record_locked(self, *args, **kwargs) -> None:
            pass

        def _render_launch_pcp_hashes(self, **kwargs):
            self.calls.append("render_pcp_hashes")
            return {"prompt_sha256": "abc"}

        def _record_launch_specialization(self, **kwargs):
            self.calls.append("record_specialization")
            return {"task_family": "general"}

        def _emit_launch_routing_receipt(self, **kwargs):
            self.calls.append("emit_routing_receipt")
            return {"receipt_id": "r1", "active_gear": "low"}

    return _TrackedOB()  # type: ignore[return-value]


def test_admit_launch_headroom_skips_blocking_on_dry_run_when_uninjected() -> None:
    with patch.object(bus_launch, "HostSmoothnessGovernor") as mock_gov:
        decision = bus_launch._admit_launch_headroom(dry_run=True)
    assert decision is None
    mock_gov.assert_not_called()


def test_admit_launch_headroom_still_runs_when_sampler_injected_in_dry_run() -> None:
    called = 0

    def _sampler() -> HeadroomSnapshot:
        nonlocal called
        called += 1
        return HeadroomSnapshot(cpu_pct=10.0, ram_pct=20.0, source="test", timestamp=0.0)

    decision = bus_launch._admit_launch_headroom(sampler=_sampler, dry_run=True)
    assert decision is not None
    assert decision.admitted is True
    assert called >= 1


def test_cmd_launch_one_uses_short_headroom_timeout_and_records_phase_timings(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def _fake_admit(**kwargs):
        captured["timeout_seconds"] = kwargs.get("timeout_seconds")
        captured["dry_run"] = kwargs.get("dry_run")
        return None

    def _fake_runner(args):
        return {"status": "launched", "phase_timings_ms": {"prepare": {"prepare_total_ms": 12.3}}}

    monkeypatch.setattr(bus_launch, "_admit_launch_headroom", _fake_admit)
    monkeypatch.setattr(bus_launch, "_run_launch_smartscript_and_s2_hooks", lambda args: {})
    monkeypatch.setattr(bus_launch, "_cmd_launch_one_runner", _fake_runner)

    args = SimpleNamespace(slot="rsi3a-test", role="builder", level="L3", dry_run=False)
    res = bus_launch.cmd_launch_one(args)

    assert captured["timeout_seconds"] == bus_launch.DEFAULT_LAUNCH_ONE_HEADROOM_TIMEOUT_S
    assert captured["dry_run"] is False
    assert isinstance(res, dict)
    timings = res["phase_timings_ms"]
    assert "headroom_ms" in timings
    assert "hooks_ms" in timings
    assert "runner_ms" in timings
    assert "total_ms" in timings
    assert timings["prepare"]["prepare_total_ms"] == 12.3


def test_context_binding_dry_run_skips_lazy_ob_getattr_and_exposes_phase_timings(tmp_path: pathlib.Path) -> None:
    accessed_attrs: list[str] = []
    ob = _make_stub_ob(track_getattr=accessed_attrs)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    _prompt, meta, _ov, _ov_id = cb._bind_pre_dispatch_context(
        ob,
        prompt_text="# Brief\nCheck fast dry-run binding.\n",
        slot="rsi3a-cb",
        level="L3",
        role="builder",
        norm_bus_lvl="l3",
        task_family="general",
        tags=["l3", "sniper"],
        title="RSI-3A CB test",
        owned_globs=["fractalpus/bus/launch.py"],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
        preloaded_capsule_injection="",
        dry_run=True,
    )

    assert "_load_verified_capsule_injection" not in accessed_attrs
    assert "_resolve_auto_specialist_overlay" not in accessed_attrs
    assert "phase_timings_ms" in meta
    assert meta["phase_timings_ms"]["capsule_dedup_skipped"] == 0.0
    assert meta["phase_timings_ms"]["context_binding_total_ms"] >= 0.0


def test_prepare_dry_run_exposes_phase_timings_and_skips_remote_routing(tmp_path: pathlib.Path) -> None:
    brief = tmp_path / "brief.md"
    brief.write_text("# Dry Run\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    ob = _make_stub_ob()
    args = argparse.Namespace(
        slot="rsi3a-prep",
        title="RSI-3A prep test",
        model="",
        tags="l3,sniper",
        brief_file=str(brief),
        handoff_from_cid="",
        output_dir=str(out_dir),
        registry_json="",
        project_id="proj-1",
        level="L3",
        role="builder",
        parent_cid="human",
        allow_unverified_parent=True,
        child_manifest="",
        handoff_file="",
        epic="9667",
        issue="9668",
        standalone_issue="",
        parent_issue="",
        pcp_pin=[],
        custom_layer=[],
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        no_central_index=True,
        owned_glob=["fractalpus/bus/launch.py"],
        allow_glob_overlap=True,
        auto_role_layer=True,
        sniper=True,
        sniper_file=["fractalpus/bus/launch.py"],
        allow_l0_model=False,
        goal=None,
        retire_old_cid="",
        no_gh_issue=False,
        allow_peer_takeover=False,
        no_jev=False,
        no_auto_overlay=False,
        disk_warn_gb=None,
        disk_block_gb=None,
        ignore_disk_guard=False,
        no_worktree_pool=True,
        no_worktree=True,
        wave_id="",
        hotfix=False,
        dry_run=True,
    )

    lf = _lf()
    with (
        patch.object(lf, "_resolve_lane_worktree_pool", return_value=None),
        patch.object(lf, "_enforce_prelaunch_disk_guard", return_value=(True, {})),
        patch.object(lf, "_route_launch_model", side_effect=AssertionError("remote route must not run in dry_run")),
    ):
        ctx = sp.prepare_launch_one_context(args, ob=ob)

    assert "exit_code" not in ctx
    assert ctx["preloaded_capsule_injection"] == ""
    assert ctx["launch_dispatch_policy"]["routing_engine"] == "dry_run_local_config"
    timings = ctx["phase_timings_ms"]
    assert "prepare_total_ms" in timings
    assert timings["capsule_ms"] == 0.0
    assert timings["cap_header_ms"] == 0.0
    assert timings["route_model_ms"] >= 0.0


def test_finalize_dry_run_merges_phase_timings_and_skips_heavy_live_side_effects(tmp_path: pathlib.Path) -> None:
    ob = _make_stub_ob()
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    args = argparse.Namespace(
        slot="rsi3a-fin",
        title="RSI-3A fin test",
        brief_file="",
        handoff_file="",
        child_manifest="",
        custom_layer=[],
        pcp_pin=[],
        shifts_dir=str(tmp_path / "shifts"),
        no_central_index=True,
        no_jev=True,
        squad_id="",
        dry_run=True,
        _launch_phase_timings_ms={"headroom_ms": 0.0, "hooks_ms": 1.2},
    )
    ctx = {
        "proj_id": "proj-1",
        "out_dir": out_dir,
        "tags": ["l3"],
        "norm_bus_lvl": "l3",
        "pcp_level": "L3",
        "pcp_role": "builder",
        "pcp_engine_role": "builder",
        "pcp_parent": "human",
        "parent_issue_val": "",
        "epic_val": "9667",
        "raw_issue": "9668",
        "is_no_gh": False,
        "is_sniper": True,
        "sniper_files": ["fractalpus/bus/launch.py"],
        "raw_owned_globs": ["fractalpus/bus/launch.py"],
        "resolved_model": "mock-model",
        "launch_dispatch_policy": {},
        "l0_goal_meta": None,
        "retire_old_cid": "",
        "resolved_cwd": tmp_path,
        "lane_pool_plan": None,
        "worktree_pool_meta": None,
        "sniper_worktree": None,
        "handoff_from_cid": "",
        "handoff_synthesis_summary": {},
        "phase_timings_ms": {"prepare_total_ms": 42.0},
    }
    disp = {
        "cid": "00000000-0000-0000-0000-000000000099",
        "used_model": "mock-model",
        "launch_utc": "2027-01-01T00:00:00Z",
        "rec": {"status": "launched", "slot": "rsi3a-fin", "conversation_id": "00000000-0000-0000-0000-000000000099"},
        "brief_text": "# Brief",
        "dispatched_prompt": "# Brief",
        "pre_dispatch_binding": {"phase_timings_ms": {"context_binding_total_ms": 5.5}},
        "pre_effective_overlay": None,
        "pre_auto_overlay_id": "",
        "pre_spec_one": {},
        "phase_timings_ms": {"dispatch_total_ms": 9.5},
    }

    buf = io.StringIO()
    with (
        patch.object(_lf(), "_register_launch_card_hint"),
        patch.object(_lf(), "_emit_bus_decision_effect"),
        redirect_stdout(buf),
    ):
        rc = sf.finalize_launch_one_lane(
            args,
            ob=ob,
            ctx=ctx,
            disp=disp,
            reg_path=None,
            budget_ops_dir=tmp_path / ".ops",
        )

    assert rc == 0
    assert "render_pcp_hashes" not in ob.calls
    assert "record_specialization" not in ob.calls
    assert "emit_routing_receipt" not in ob.calls

    rec = json.loads(buf.getvalue().strip().splitlines()[-1])
    pt = rec["phase_timings_ms"]
    assert pt["headroom_ms"] == 0.0
    assert pt["hooks_ms"] == 1.2
    assert pt["prepare"]["prepare_total_ms"] == 42.0
    assert pt["dispatch"]["dispatch_total_ms"] == 9.5
    assert pt["context_binding"]["context_binding_total_ms"] == 5.5
    assert pt["finalize"]["pcp_hashes_ms"] == 0.0
    assert pt["finalize"]["routing_receipt_ms"] == 0.0
    assert pt["total_ms"] > 0.0
