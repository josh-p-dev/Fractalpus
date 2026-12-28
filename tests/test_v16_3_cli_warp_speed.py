"""Behavioral tests for V16-3 CLI Warp Speed (status, doctor, capabilities --verify-live)."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from fractalpus.doctor_cells.worktrees_shifts import _check_shifts_orphaned_cards
from fractalpus.organ_probes import subpackage_wiring_coverage as swc
from fractalpus.status_reader import read_status


def test_status_reader_skips_staleness_and_non_card_files(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    # Genuine active shift card
    (shifts_dir / "active-card.json").write_text(
        json.dumps({"conversation_id": "cid-1", "status": "active", "lane": "lane-a"}),
        encoding="utf-8",
    )
    # Retired / archived cards should NOT count as working
    (shifts_dir / "retired-card.json").write_text(
        json.dumps({"conversation_id": "cid-2", "status": "retired", "lane": "lane-b"}),
        encoding="utf-8",
    )
    (shifts_dir / "archived-card.json").write_text(
        json.dumps({"conversation_id": "cid-3", "status": "active", "archived": True, "lane": "lane-c"}),
        encoding="utf-8",
    )
    # Non-card noise files that must be ignored
    (shifts_dir / "00000000-0000-0000-0000-.303030.staleness.json").write_text(
        json.dumps({"stale": True}),
        encoding="utf-8",
    )
    (shifts_dir / "card.lock.json").write_text(json.dumps({"pid": 123}), encoding="utf-8")
    (shifts_dir / ".hidden.json").write_text(json.dumps({"status": "active"}), encoding="utf-8")
    (shifts_dir / "metadata_only.json").write_text(json.dumps({"foo": "bar"}), encoding="utf-8")

    st = read_status(tmp_path, ops_dir=ops_dir, shifts_dir=shifts_dir, include_telemetry=False)
    progress = st["progress"]
    assert progress["working"] == 1
    assert progress["done"] == 2
    assert progress["total"] == 3
    lane_names = {lane["name"] for lane in st["lanes"]}
    assert lane_names == {"active-card", "retired-card", "archived-card"}


def test_doctor_shifts_check_skips_staleness_files(tmp_path: Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)
    (shifts_dir / "foo.staleness.json").write_text(
        json.dumps({"status": "active", "orphaned": True}),
        encoding="utf-8",
    )
    (shifts_dir / ".hidden.json").write_text(
        json.dumps({"status": "active", "orphaned": True}),
        encoding="utf-8",
    )

    res = _check_shifts_orphaned_cards(tmp_path, {"apply_fix": False, "yes": False})
    assert res["status"] == "ok"


def test_capabilities_verify_live_honest_timeout(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    from fractalpus.commands.cli_cells import doctor_caps_cell as dcc

    monkeypatch.setenv("FRACTALPUS_CAPABILITIES_PROBE_TIMEOUT_S", "0.15")
    monkeypatch.setattr(dcc, "_collect_capabilities", lambda repo, pr: {
        "installed_version": {"wheel": "1.0.0", "plugin": "1.0.0"},
        "stale_checkout_detected": False,
        "stale_checkout_detail": "ok",
        "subsystems": {},
    })

    class _FakeCD:
        @staticmethod
        def probe_environment(_repo: Path) -> dict[str, Any]:
            return {"ok": True}

    class _SlowLP:
        @staticmethod
        def run_live_probes(**_kwargs: Any) -> dict[str, Any]:
            time.sleep(1.0)
            return {"ok": True, "probes": [], "summary": {}}

    def _fake_import(name: str, **_kwargs: Any) -> Any:
        if name == "capability_discovery":
            return _FakeCD
        if name == "live_probes":
            return _SlowLP
        raise ImportError(name)

    monkeypatch.setattr(dcc, "_import_fractalpus_module", _fake_import)
    monkeypatch.setattr(dcc, "_collect_wiring_backlog_summary", lambda _r: {"ok": True, "sync": {"open_count": 0}})
    monkeypatch.setattr(dcc, "_collect_octopus_ledger_mcp_summary", lambda _r: {"ok": True, "tool_names": []})

    args = argparse.Namespace(
        repo=str(tmp_path),
        verify_live=True,
        live_network=False,
        json=True,
        out=None,
    )
    t0 = time.perf_counter()
    rc = dcc.cmd_capabilities(args)
    dt = time.perf_counter() - t0
    assert rc == 1
    assert dt < 0.8
    out = json.loads(capsys.readouterr().out)
    assert out["live_probes"]["status"] == "TIMED_OUT"


def test_subpackage_wiring_ast_cache_roundtrip_and_invalidation(tmp_path: Path) -> None:
    pkg = tmp_path / "fractalpus" / "alpha"
    pkg.mkdir(parents=True)
    (tmp_path / ".ops").mkdir(parents=True)
    mod_file = pkg / "__init__.py"
    mod_file.write_text("x = 1\n", encoding="utf-8")

    r1 = swc.audit_subpackage_wiring(tmp_path)
    cache_file = tmp_path / ".ops" / ".cache" / "subpackage_wiring_ast_cache.json"
    assert cache_file.is_file()

    # Warm run should match exactly
    r2 = swc.audit_subpackage_wiring(tmp_path)
    assert r2["counts"] == r1["counts"]

    # Mutate file size/mtime and verify cache invalidates cleanly
    beta = tmp_path / "fractalpus" / "beta"
    beta.mkdir(parents=True)
    (beta / "__init__.py").write_text("y = 2\n", encoding="utf-8")
    mod_file.write_text("import fractalpus.beta\nx = 2\n", encoding="utf-8")
    r3 = swc.audit_subpackage_wiring(tmp_path)
    assert r3["counts"]["total"] == 2
