"""Unmocked behavioral tests for COMP-4 (#9926): native routing cutover budget & warm cache."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from fractalpus.bus.launch_cells import route_cache_cell as rc
from fractalpus.bus.launch_cells import single_prepare as sp
from fractalpus.bus_cells import role_routing_cell as rrc
from fractalpus.organ_probes.compounding_vitality_probe import (
    evaluate_compounding_vitality,
)


def _make_stub_ob(*, route_fn=None) -> SimpleNamespace:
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
            self.route_calls = 0
            self._lock = threading.Lock()
            self._last_policy: dict[str, object] | None = None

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
            return explicit or "comp4-test"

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
            return None

        def _enforce_peer_swarm_fairness(self, **kwargs) -> None:
            return None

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

        def route_model_for_role(self, level: str, role: str, *, explicit: str = "", **kwargs) -> str:
            with self._lock:
                self.route_calls += 1
            if route_fn is not None:
                model, policy = route_fn(level, role, explicit=explicit, **kwargs)
                self._last_policy = policy
                return model
            self._last_policy = {"routing_engine": "native", "binary_sha256": "abc123"}
            return "test-native-model"

        def get_last_dispatch_policy(self) -> dict[str, object] | None:
            return self._last_policy

    return _StubOB()  # type: ignore[return-value]


def _make_args(tmp_path: pathlib.Path, **overrides) -> argparse.Namespace:
    brief = tmp_path / "brief.md"
    if not brief.exists():
        brief.write_text("# COMP-4 test brief\n", encoding="utf-8")
    shifts = tmp_path / ".ops" / "shifts"
    shifts.mkdir(parents=True, exist_ok=True)
    defaults = {
        "slot": "comp4_test",
        "title": "COMP-4 test",
        "model": "",
        "tags": "l2,builder",
        "brief_file": str(brief),
        "handoff_from_cid": "",
        "output_dir": str(shifts / "comp4_test"),
        "registry_json": "",
        "project_id": "comp4-test",
        "level": "L2",
        "role": "builder",
        "parent_cid": "human",
        "allow_unverified_parent": True,
        "child_manifest": "",
        "handoff_file": "",
        "epic": "9920",
        "issue": "9926",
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
        "dry_run": False,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _setup_fake_native_bin(tmp_path: pathlib.Path, content: bytes = b"native-bin-v1") -> pathlib.Path:
    bin_path = tmp_path / "bin" / "fractalpus-native.exe"
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    bin_path.write_bytes(content)
    return bin_path


def test_os_aware_default_route_budget_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_LAUNCH_ROUTE_BUDGET_S", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert sp._get_route_budget_s() >= 5.0

    monkeypatch.setattr(sys, "platform", "linux")
    assert sp._get_route_budget_s() >= 3.0

    monkeypatch.setenv("FRACTALPUS_LAUNCH_ROUTE_BUDGET_S", "7.25")
    assert sp._get_route_budget_s() == pytest.approx(7.25)


def test_cold_native_call_2s_succeeds_under_new_default_budget(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_LAUNCH_ROUTE_BUDGET_S", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_GH_BINDING_CACHE", raising=False)
    fake_bin = _setup_fake_native_bin(tmp_path, b"comp4-cold-2s-bin")
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(fake_bin))
    monkeypatch.setenv("FRACTALPUS_GEAR", "cruise")
    sp._ROUTE_MEMO_CACHE.clear()

    def _cold_2s_native(level: str, role: str, *, explicit: str = "", **kwargs):
        time.sleep(2.0)
        sha = rc.resolve_active_binary_sha256(tmp_path)
        return (
            "verified-native-model-2s",
            {
                "routing_engine": "native",
                "binary_sha256": sha,
                "selection_receipt": {
                    "engine": "native",
                    "topology": "SingleAgent",
                    "fallback_reason": None,
                    "binary_sha256": sha,
                },
            },
        )

    ob = _make_stub_ob(route_fn=_cold_2s_native)
    args = _make_args(tmp_path, level="L2", role="builder")

    ctx = sp.prepare_launch_one_context(args, ob=ob)
    assert ctx["resolved_model"] == "verified-native-model-2s"
    assert ctx["launch_dispatch_policy"]["routing_engine"] == "native"
    assert ctx["launch_dispatch_policy"].get("fallback_reason") is None
    assert ob.route_calls == 1

    cache_path = rc.resolve_route_cache_path(tmp_path)
    assert cache_path.is_file()
    cache_payload = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cache_payload["version"] == rc.ROUTE_CACHE_SCHEMA_VERSION
    assert len(cache_payload["entries"]) == 1


def test_persistent_warm_cache_hit_under_50ms_and_invalidates_on_sha_gear_config(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_LAUNCH_ROUTE_BUDGET_S", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_GH_BINDING_CACHE", raising=False)
    monkeypatch.delenv("FRACTALPUS_ROUTE_CACHE_TTL_S", raising=False)
    fake_bin = _setup_fake_native_bin(tmp_path, b"comp4-bin-v1")
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(fake_bin))
    monkeypatch.setenv("FRACTALPUS_GEAR", "cruise")
    ops_cfg = tmp_path / ".ops" / "fractalpus.json"
    ops_cfg.parent.mkdir(parents=True, exist_ok=True)
    ops_cfg.write_text(json.dumps({"gear_state": {"active_gear": "cruise"}}), encoding="utf-8")
    sp._ROUTE_MEMO_CACHE.clear()

    def _native_router(level: str, role: str, *, explicit: str = "", **kwargs):
        sha = rc.resolve_active_binary_sha256(tmp_path)
        return (
            f"native-{sha[:6]}",
            {
                "routing_engine": "native",
                "binary_sha256": sha,
                "selection_receipt": {
                    "engine": "native",
                    "topology": "SingleAgent",
                    "fallback_reason": None,
                    "binary_sha256": sha,
                },
            },
        )

    ob = _make_stub_ob(route_fn=_native_router)
    args = _make_args(tmp_path, level="L2", role="builder")

    # Cold call populates persistent warm cache.
    ctx_cold = sp.prepare_launch_one_context(args, ob=ob)
    sha_v1 = rc.resolve_active_binary_sha256(tmp_path)
    assert ctx_cold["resolved_model"] == f"native-{sha_v1[:6]}"
    assert ob.route_calls == 1

    # Simulate a fresh CLI process by clearing the in-process memo cache.
    sp._ROUTE_MEMO_CACHE.clear()
    t0 = time.perf_counter()
    ctx_warm = sp.prepare_launch_one_context(args, ob=ob)
    warm_ms = (time.perf_counter() - t0) * 1000.0
    assert ctx_warm["resolved_model"] == f"native-{sha_v1[:6]}"
    assert ctx_warm["launch_dispatch_policy"]["cache_hit"] is True
    assert ctx_warm["launch_dispatch_policy"]["routing_engine"] == "native"
    assert ob.route_calls == 1
    assert warm_ms < 250.0
    assert ctx_warm["phase_timings_ms"]["route_model_ms"] < 50.0

    # Binary SHA-256 change invalidates cache.
    fake_bin.write_bytes(b"comp4-bin-v2-different-sha")
    sp._ROUTE_MEMO_CACHE.clear()
    ctx_v2 = sp.prepare_launch_one_context(args, ob=ob)
    sha_v2 = rc.resolve_active_binary_sha256(tmp_path)
    assert sha_v2 != sha_v1
    assert ctx_v2["resolved_model"] == f"native-{sha_v2[:6]}"
    assert ob.route_calls == 2

    # Active gear change invalidates cache.
    monkeypatch.setenv("FRACTALPUS_GEAR", "overdrive")
    sp._ROUTE_MEMO_CACHE.clear()
    sp.prepare_launch_one_context(args, ob=ob)
    assert ob.route_calls == 3

    # Config fingerprint change invalidates cache.
    ops_cfg.write_text(json.dumps({"gear_state": {"active_gear": "overdrive"}, "marker": 2}), encoding="utf-8")
    sp._ROUTE_MEMO_CACHE.clear()
    sp.prepare_launch_one_context(args, ob=ob)
    assert ob.route_calls == 4


def test_python_fallback_and_timeout_are_never_cached_as_native_hits(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_GH_BINDING_CACHE", raising=False)
    fake_bin = _setup_fake_native_bin(tmp_path, b"comp4-fallback-bin")
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(fake_bin))
    monkeypatch.setenv("FRACTALPUS_GEAR", "cruise")
    sha = rc.resolve_active_binary_sha256(tmp_path)
    sp._ROUTE_MEMO_CACHE.clear()

    # 1. Explicit python_fallback policy must never be persisted to disk.
    stored = rc.store_cached_route_decision(
        repo_root=tmp_path,
        level="l2",
        role="builder",
        gear="cruise",
        binary_sha256=sha,
        config_fingerprint="none",
        model="fallback-model",
        policy={"routing_engine": "python_fallback", "fallback_reason": "native_timeout"},
    )
    assert stored is False
    assert not rc.resolve_route_cache_path(tmp_path).exists()

    # 2. A native-looking policy that carries a fallback_reason must be rejected too.
    stored_dishonest = rc.store_cached_route_decision(
        repo_root=tmp_path,
        level="l2",
        role="builder",
        gear="cruise",
        binary_sha256=sha,
        config_fingerprint="none",
        model="fake-native",
        policy={"routing_engine": "native", "fallback_reason": "route_budget_exceeded"},
    )
    assert stored_dishonest is False
    assert not rc.resolve_route_cache_path(tmp_path).exists()

    # 3. Real timeout under explicit short budget writes an honest fallback receipt and caches nothing.
    monkeypatch.setenv("FRACTALPUS_LAUNCH_ROUTE_BUDGET_S", "0.1")
    release_evt = threading.Event()

    def _timeout_router(*_a, **_kw):
        release_evt.wait(timeout=2.0)
        return ("never-used", {"routing_engine": "native", "binary_sha256": sha})

    ob = _make_stub_ob(route_fn=_timeout_router)
    args = _make_args(tmp_path, level="L2", role="builder")
    try:
        ctx = sp.prepare_launch_one_context(args, ob=ob)
    finally:
        release_evt.set()

    assert ctx["launch_dispatch_policy"]["fallback_reason"] == "route_budget_exceeded"
    assert not rc.resolve_route_cache_path(tmp_path).exists()
    assert not sp._ROUTE_MEMO_CACHE

    receipts_path = rc.resolve_route_receipts_path(tmp_path)
    assert receipts_path.is_file()
    rows = [json.loads(line) for line in receipts_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["routing_engine"] == "python_fallback"
    assert rows[0]["fallback_reason"] == "route_budget_exceeded"


def test_compounding_vitality_probe_loop4_reports_healthy_on_emitted_receipts(
    tmp_path: pathlib.Path,
) -> None:
    # Emit 1 cold native receipt + 1 honest python_fallback receipt via role_routing_cell,
    # plus 1 warm native cache hit receipt via route_cache_cell.
    rrc.emit_bus_routing_receipt(
        tmp_path,
        selection_receipt={
            "engine": "native",
            "level": "l2",
            "role": "builder",
            "model": "native-model-a",
            "gear": "cruise",
            "topology": "SingleAgent",
            "fallback_reason": None,
            "binary_sha256": "deadbeef",
        },
        cache_hit=False,
        source="role_routing_cell",
    )
    rc.append_routing_receipt(
        tmp_path,
        routing_engine="native",
        level="l2",
        role="builder",
        model="native-model-a",
        gear="cruise",
        topology="SingleAgent",
        binary_sha256="deadbeef",
        cache_hit=True,
        source="persistent_route_cache",
    )
    rrc.emit_bus_routing_receipt(
        tmp_path,
        selection_receipt={
            "engine": "python",
            "level": "l2",
            "role": "builder",
            "model": "fallback-model-b",
            "gear": "cruise",
            "topology": "SingleAgent",
            "fallback_reason": "native_timeout",
            "binary_sha256": "",
        },
        cache_hit=False,
        source="role_routing_cell",
    )

    report = evaluate_compounding_vitality(tmp_path, strict=False)
    loop4 = report["loops"]["native_routing_cutover"]
    assert loop4["healthy"] is True, loop4
    assert loop4["status"] == "HEALTHY"
    assert loop4["native_hits"] == 2
    assert loop4["python_fallback_hits"] == 1
    assert loop4["native_hit_rate"] >= 0.5
    assert "bus_routing_receipts.jsonl" in loop4["sources_scanned"]
