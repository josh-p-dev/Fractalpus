"""Behavioral tests for SING-29A (#9823): single_prepare.py <1.5s launch cure."""
from __future__ import annotations

import argparse
import json
import pathlib
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fractalpus import config_loader
from fractalpus.bus.launch_cells import single_prepare as sp


def _make_stub_ob(
    *,
    bind_fn=None,
    peer_fn=None,
) -> SimpleNamespace:
    class _StubPCP:
        VALID_ROLES = ("coordinator", "researcher", "builder", "skeptic")

        @staticmethod
        def normalize_level(level: str) -> str:
            return str(level or "l2").strip().lower()

        @staticmethod
        def resolve_shifts_dir(*, ws_root=None, explicit_shifts_dir=None):
            return (
                pathlib.Path(explicit_shifts_dir)
                if explicit_shifts_dir
                else pathlib.Path(ws_root or ".") / ".ops" / "shifts"
            )

    class _StubOB:
        def __init__(self) -> None:
            self.pcp_engine = _StubPCP()
            self._disk_guard = None
            self.bind_calls = 0
            self.peer_calls = 0
            self._lock = threading.Lock()

        def _infer_level_and_role(self, *, slot="", tags=(), title=""):
            return "L2", "builder"

        def normalize_bus_level(self, level: str) -> str:
            return str(level or "l2").strip().lower()

        def _format_level_display(self, level: str) -> str:
            return str(level or "l2").upper()

        def normalize_composable_role(self, role: str) -> str:
            return str(role or "builder").strip().lower()

        def _map_role_for_pcp_engine(self, role: str) -> str:
            return str(role or "builder").strip().lower()

        def resolve_project_id(self, explicit="", *, cwd=None) -> str:
            return explicit or "test-proj"

        def _validate_and_resolve_output_dir(
            self, out_dir="", *, slot="", repo_root=None, shifts_dir=""
        ):
            p = pathlib.Path(out_dir)
            return p, str(p / "DONE.json")

        def normalize_owned_glob(self, g: str) -> str:
            return str(g).replace("\\", "/")

        def _validate_explicit_parent_cid(
            self, cid, *, shifts_dir=None, allow_unverified=False
        ):
            return True, ""

        def _resolve_env_parent_cid(self) -> str:
            return "human"

        def _enforce_gh_issue_binding(self, **kwargs) -> None:
            with self._lock:
                self.bind_calls += 1
            if bind_fn is not None:
                bind_fn(**kwargs)

        def _enforce_peer_swarm_fairness(self, **kwargs) -> None:
            with self._lock:
                self.peer_calls += 1
            if peer_fn is not None:
                peer_fn(**kwargs)

        def _format_capability_hints_header(self, cwd, *, task_context="") -> str:
            return ""

        def _load_verified_capsule_injection(self, **kwargs) -> str:
            return ""

        def format_scars_for_launch(self, repo_root, *, owned_globs=(), tags=()) -> str:
            return ""

        def _enrich_brief_with_rsi(self, **kwargs) -> str:
            return kwargs["brief_text"]

        def build_dry_role_prompt(self, brief_text, *, level="", role="") -> str:
            return brief_text

    return _StubOB()  # type: ignore[return-value]


def _make_args(tmp_path: pathlib.Path, *, dry_run: bool = False, **overrides) -> argparse.Namespace:
    brief = tmp_path / "brief.md"
    if not brief.exists():
        brief.write_text("# SING-29A test brief\n", encoding="utf-8")
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True, exist_ok=True)
    defaults = {
        "slot": "sing29a_test",
        "title": "SING-29A test",
        "model": "",
        "tags": "l2,builder",
        "brief_file": str(brief),
        "handoff_from_cid": "",
        "output_dir": str(shifts / "sing29a_test"),
        "registry_json": "",
        "project_id": "test-proj",
        "level": "L2",
        "role": "builder",
        "parent_cid": "human",
        "allow_unverified_parent": True,
        "child_manifest": "",
        "handoff_file": "",
        "epic": "9820",
        "issue": "9823",
        "standalone_issue": "",
        "parent_issue": "",
        "pcp_pin": [],
        "custom_layer": [],
        "repo_root": str(tmp_path),
        "shifts_dir": str(shifts),
        "no_central_index": True,
        "owned_glob": ["fractalpus/bus/launch_cells/single_prepare.py"],
        "allow_glob_overlap": True,
        "auto_role_layer": False,
        "sniper": False,
        "sniper_file": [],
        "allow_l0_model": False,
        "goal": None,
        "retire_old_cid": "",
        "no_gh_issue": False,
        "allow_peer_takeover": False,
        "no_jev": False,
        "no_auto_overlay": False,
        "disk_warn_gb": None,
        "disk_block_gb": None,
        "ignore_disk_guard": True,
        "no_worktree_pool": True,
        "no_worktree": True,
        "no_cache": False,
        "wave_id": "",
        "hotfix": False,
        "dry_run": dry_run,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _make_stub_lf(route_fn):
    return SimpleNamespace(
        _is_worktree_pool_disabled=lambda args: True,
        _resolve_lane_worktree_pool=lambda *a, **kw: None,
        _extract_worktree_pool_metadata=lambda plan: {},
        _is_coordinator_lane=lambda lvl, role: False,
        _enforce_prelaunch_disk_guard=lambda *a, **kw: (True, {}),
        _route_launch_model=route_fn,
        prepend_preserving_leading_slash_command=lambda prefix, body: f"{prefix}\n{body}" if prefix else body,
        preserve_leading_slash_command_across=lambda prev, nxt: nxt,
        _append_push_closeout_mandate=lambda body, *, parent_cid="": body,
        _emit_bus_decision_effect=lambda **kw: None,
    )


def test_gh_binding_runs_concurrently_and_burst_hits_cache_under_50ms(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_GH_BINDING_CACHE", raising=False)
    monkeypatch.delenv("FRACTALPUS_GH_BINDING_CACHE_TTL_S", raising=False)
    sp._ROUTE_MEMO_CACHE.clear()

    barrier = threading.Barrier(2, timeout=2.0)

    def _slow_bind(**_kw) -> None:
        barrier.wait()
        time.sleep(0.15)

    def _slow_peer(**_kw) -> None:
        barrier.wait()
        time.sleep(0.15)

    ob = _make_stub_ob(bind_fn=_slow_bind, peer_fn=_slow_peer)
    lf = _make_stub_lf(lambda *a, **kw: ("test-local-model", {"routing_engine": "stub"}))
    args = _make_args(tmp_path, dry_run=False)

    with patch.object(sp, "_lf", return_value=lf):
        ctx1 = sp.prepare_launch_one_context(args, ob=ob)
        assert "exit_code" not in ctx1
        assert ob.bind_calls == 1
        assert ob.peer_calls == 1
        # Both ran concurrently in prep_exec (barrier would deadlock if serial).
        assert ctx1["phase_timings_ms"]["gh_binding_ms"] < 1500.0

        cache_path = tmp_path / ".ops" / "cache" / "gh_binding_cache.json"
        assert cache_path.is_file()
        cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
        assert cache_data.get("version") == 1
        assert len(cache_data.get("entries", {})) == 2

        # Second burst launch on same Epic/Issue must hit cache in <50ms.
        ctx2 = sp.prepare_launch_one_context(args, ob=ob)
        assert "exit_code" not in ctx2
        assert ob.bind_calls == 1
        assert ob.peer_calls == 1
        assert ctx2["phase_timings_ms"]["gh_binding_ms"] < 50.0


def test_gh_binding_cache_expires_after_ttl(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_GH_BINDING_CACHE", raising=False)
    monkeypatch.setenv("FRACTALPUS_GH_BINDING_CACHE_TTL_S", "0.05")
    sp._ROUTE_MEMO_CACHE.clear()

    ob = _make_stub_ob()
    lf = _make_stub_lf(lambda *a, **kw: ("test-local-model", {"routing_engine": "stub"}))
    args = _make_args(tmp_path, dry_run=False)

    with patch.object(sp, "_lf", return_value=lf):
        sp.prepare_launch_one_context(args, ob=ob)
        assert ob.bind_calls == 1
        assert ob.peer_calls == 1

        time.sleep(0.08)
        sp.prepare_launch_one_context(args, ob=ob)
        assert ob.bind_calls == 2
        assert ob.peer_calls == 2


def test_gh_binding_cache_never_caches_errors_and_honors_bypass(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_GH_BINDING_CACHE", raising=False)
    monkeypatch.delenv("FRACTALPUS_GH_BINDING_CACHE_TTL_S", raising=False)
    sp._ROUTE_MEMO_CACHE.clear()

    should_fail = True

    def _maybe_fail(**_kw) -> None:
        if should_fail:
            raise RuntimeError("issue #9823 is CLOSED")

    ob = _make_stub_ob(bind_fn=_maybe_fail)
    lf = _make_stub_lf(lambda *a, **kw: ("test-local-model", {"routing_engine": "stub"}))
    args = _make_args(tmp_path, dry_run=False)

    with patch.object(sp, "_lf", return_value=lf):
        with pytest.raises(RuntimeError, match="CLOSED"):
            sp.prepare_launch_one_context(args, ob=ob)
        assert ob.bind_calls == 1

        cache_path = tmp_path / ".ops" / "cache" / "gh_binding_cache.json"
        if cache_path.exists():
            entries = json.loads(cache_path.read_text(encoding="utf-8")).get("entries", {})
            assert not any("gh_bind" in k for k in entries)

        # Second call still fails closed (error was never cached).
        with pytest.raises(RuntimeError, match="CLOSED"):
            sp.prepare_launch_one_context(args, ob=ob)
        assert ob.bind_calls == 2

        # Once healthy, cache populates.
        should_fail = False
        sp.prepare_launch_one_context(args, ob=ob)
        assert ob.bind_calls == 3

        # Bypass via --no-cache.
        args_nc = _make_args(tmp_path, dry_run=False, no_cache=True)
        sp.prepare_launch_one_context(args_nc, ob=ob)
        assert ob.bind_calls == 4

        # Bypass via env var.
        monkeypatch.setenv("FRACTALPUS_DISABLE_GH_BINDING_CACHE", "1")
        sp.prepare_launch_one_context(args, ob=ob)
        assert ob.bind_calls == 5


def test_gh_binding_cache_recovers_from_corrupt_json(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_GH_BINDING_CACHE", raising=False)
    sp._ROUTE_MEMO_CACHE.clear()

    cache_path = tmp_path / ".ops" / "cache" / "gh_binding_cache.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text("{corrupt-json", encoding="utf-8")

    ob = _make_stub_ob()
    lf = _make_stub_lf(lambda *a, **kw: ("test-local-model", {"routing_engine": "stub"}))
    args = _make_args(tmp_path, dry_run=False)

    with patch.object(sp, "_lf", return_value=lf):
        ctx = sp.prepare_launch_one_context(args, ob=ob)
        assert "exit_code" not in ctx
        assert ob.bind_calls == 1
        repaired = json.loads(cache_path.read_text(encoding="utf-8"))
        assert repaired["version"] == 1
        assert len(repaired["entries"]) == 2


def test_slow_route_launch_model_is_bounded_and_falls_back_locally(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_LAUNCH_ROUTE_BUDGET_S", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_GH_BINDING_CACHE", raising=False)
    sp._ROUTE_MEMO_CACHE.clear()

    route_calls = 0

    def _slow_route(*_a, **_kw):
        nonlocal route_calls
        route_calls += 1
        time.sleep(5.0)
        return ("never-reached-model", {"routing_engine": "slow_remote"})

    ob = _make_stub_ob()
    lf = _make_stub_lf(_slow_route)
    args = _make_args(tmp_path, dry_run=False, level="L2", role="builder")

    cfg = config_loader.load_config(tmp_path)
    expected_model = str(config_loader.resolve_model("l2", cfg=cfg) or "").strip()
    is_banned, _ = config_loader.is_model_banned(expected_model, allow_l0=False, cfg=cfg)
    assert expected_model and not is_banned

    with patch.object(sp, "_lf", return_value=lf):
        t0 = time.perf_counter()
        ctx = sp.prepare_launch_one_context(args, ob=ob)
        elapsed_s = time.perf_counter() - t0

    assert elapsed_s <= 1.7, f"route budget exceeded: {elapsed_s:.3f}s (> 1.7s)"
    assert ctx["resolved_model"] == expected_model
    assert ctx["launch_dispatch_policy"]["fallback_reason"] == "route_budget_exceeded"
    assert ctx["launch_dispatch_policy"]["routing_engine"] == "local_config_fallback"
    assert route_calls == 1
    # Timeout fallback must never populate memo cache.
    assert not sp._ROUTE_MEMO_CACHE


def test_route_model_memoizes_by_level_role_gear_when_explicit_unset(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_GH_BINDING_CACHE", raising=False)
    sp._ROUTE_MEMO_CACHE.clear()

    route_calls = 0

    def _fast_route(*_a, **_kw):
        nonlocal route_calls
        route_calls += 1
        return ("memoized-model", {"routing_engine": "stub_router"})

    ob = _make_stub_ob()
    lf = _make_stub_lf(_fast_route)
    args = _make_args(tmp_path, dry_run=False, level="L2", role="builder", model="")

    with patch.object(sp, "_lf", return_value=lf):
        ctx1 = sp.prepare_launch_one_context(args, ob=ob)
        ctx2 = sp.prepare_launch_one_context(args, ob=ob)

    assert route_calls == 1
    assert ctx1["resolved_model"] == "memoized-model"
    assert ctx2["resolved_model"] == "memoized-model"
