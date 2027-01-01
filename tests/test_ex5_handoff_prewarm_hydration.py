"""Behavioral tests for YELLOW 75% handoff pre-warm, hydration, and PCP engine."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells import handoff_prewarm_cell
from fractalpus.consolidation import handoff_prewarm

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_hydration_cell() -> Any:
    path = REPO_ROOT / "hooks" / "session_start_cells" / "pcp_hydration_cell.py"
    spec = importlib.util.spec_from_file_location("pcp_hydration_cell_ex5_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_pcp_engine() -> Any:
    path = REPO_ROOT / "scripts" / "pcp_engine.py"
    spec = importlib.util.spec_from_file_location("pcp_engine_ex5_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_prewarm_sync_idempotent_per_milestone_and_verified(tmp_path: Path) -> None:
    cid = "test-cid-yy2-001"
    first = handoff_prewarm.run_prewarm_sync(
        tmp_path,
        cid,
        context_pct=75.0,
        step_index=12,
    )
    assert first["ok"] is True
    assert first["status"] == "prewarmed"
    assert first["milestone_pct"] == 70

    cache_dir = handoff_prewarm.handoff_cache_dir(tmp_path, cid)
    assert (cache_dir / "SHIFT_HANDOFF.md").is_file()
    assert (cache_dir / "SHIFT_HANDOFF.json").is_file()
    assert (cache_dir / "SHIFT_HANDOFF_INDEX.json").is_file()

    # Second call at same (cid, milestone=70, step_index=12) must skip via lockfile.
    second = handoff_prewarm.run_prewarm_sync(
        tmp_path,
        cid,
        context_pct=76.5,
        step_index=12,
    )
    assert second["ok"] is True
    assert second["status"] == "skipped_already_prewarmed"

    # Next 10% milestone (85% -> milestone 80) runs again.
    third = handoff_prewarm.run_prewarm_sync(
        tmp_path,
        cid,
        context_pct=85.0,
        step_index=12,
    )
    assert third["ok"] is True
    assert third["status"] == "prewarmed"
    assert third["milestone_pct"] == 80

    inspected = handoff_prewarm.inspect_prewarmed_handoff(tmp_path, cid)
    assert inspected["ok"] is True
    assert inspected["status"] == "verified"
    assert inspected["checks"] == {"markdown": True, "json": True}


def test_inspect_detects_tampered_artifact(tmp_path: Path) -> None:
    cid = "test-cid-tamper"
    res = handoff_prewarm.run_prewarm_sync(tmp_path, cid, context_pct=75.0, step_index=3)
    assert res["ok"] is True

    cache_dir = handoff_prewarm.handoff_cache_dir(tmp_path, cid)
    md_path = cache_dir / "SHIFT_HANDOFF.md"
    md_path.write_text("tampered content\n", encoding="utf-8")

    inspected = handoff_prewarm.inspect_prewarmed_handoff(tmp_path, cid)
    assert inspected["ok"] is False
    assert inspected["status"] == "integrity_mismatch"
    assert inspected["checks"]["markdown"] is False
    assert inspected["checks"]["json"] is True


def test_cli_cell_registers_handoff_prewarm_and_inspect(tmp_path: Path) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    registered = handoff_prewarm_cell.register_parser(sub)
    assert "handoff" in registered

    args = parser.parse_args(
        [
            "handoff",
            "prewarm",
            "--cid",
            "cli-cid-1",
            "--repo-root",
            str(tmp_path),
            "--context-pct",
            "75",
            "--step-index",
            "5",
            "--sync",
            "--json",
        ]
    )
    rc = args.func(args)
    assert rc == 0

    args_inspect = parser.parse_args(
        [
            "handoff",
            "inspect",
            "--cid",
            "cli-cid-1",
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    rc_ins = args_inspect.func(args_inspect)
    assert rc_ins == 0


def test_read_latest_shift_capsule_hint_preserves_long_invariants(tmp_path: Path) -> None:
    hydration = _load_hydration_cell()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    long_inv_1 = "Invariant one: " + ("preserve full safety and context details " * 5).strip()
    long_inv_2 = "Invariant two: " + ("never mangle active blockers mid sentence " * 5).strip()
    capsule = {
        "schema_version": "shift_capsule/v1",
        "capsule_id": "cap-yy2-123456",
        "scope_id": "yy2-scope",
        "wave_id": "yy2",
        "git_head_sha": "612de6f9abcd",
        "freshness_status": "fresh",
        "invariants": [
            {"text": long_inv_1, "stale": False},
            {"text": long_inv_2, "stale": False},
        ],
        "verified_receipts": [
            {"cmd": "pytest -q tests/test_ex5_handoff_prewarm_hydration.py", "exit_code": 0, "stale": False},
        ],
    }
    (ops_dir / "shift_capsule.json").write_text(json.dumps(capsule), encoding="utf-8")

    hint = hydration.read_latest_shift_capsule_hint(tmp_path)
    assert "cap-yy2-1234" in hint
    assert len(hint) > 340
    assert long_inv_1 in hint
    assert long_inv_2 in hint
    assert "pytest -q tests/test_ex5_handoff_prewarm_hydration.py" in hint


def test_pcp_engine_default_max_pcp_chars_fallback(monkeypatch: Any) -> None:
    engine = _load_pcp_engine()
    monkeypatch.setattr(engine.config_loader, "resolve_shift_budgets", lambda **_kwargs: {})
    budgets = engine._resolve_shift_budgets()
    assert budgets["max_pcp_chars"] == 32768


def test_prewarm_sync_binds_real_handoff_organ_signature(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Regression test for #7761: ensure run_prewarm_sync matches real organ kwargs."""
    from fractalpus.consolidation import full_session_handoff_organ as organ

    real_fn = organ.synthesize_lossless_shift_handoff
    captured_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _offline_passthrough(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured_calls.append((args, dict(kwargs)))
        kwargs["live_s1"] = False
        kwargs["live_s2"] = False
        return real_fn(*args, **kwargs)

    monkeypatch.setattr(organ, "synthesize_lossless_shift_handoff", _offline_passthrough)

    cid = "test-cid-7761-real-organ"
    res = handoff_prewarm.run_prewarm_sync(
        tmp_path,
        cid,
        context_pct=75.0,
        step_index=9,
    )
    assert res["ok"] is True
    assert res["status"] == "prewarmed"
    assert res["source"] == "full_session_handoff_organ"
    assert len(captured_calls) == 1
    _args, call_kwargs = captured_calls[0]
    assert call_kwargs["outgoing_cid"] == cid
    assert call_kwargs["repo_root"] == tmp_path.resolve()
    assert call_kwargs["output_dir"] == handoff_prewarm.handoff_cache_dir(tmp_path, cid)

    index_path = handoff_prewarm.handoff_cache_dir(tmp_path, cid) / "SHIFT_HANDOFF_INDEX.json"
    index_data = json.loads(index_path.read_text(encoding="utf-8"))
    assert index_data["source"] == "full_session_handoff_organ"
    assert index_data["conversation_id"] == cid

    inspected = handoff_prewarm.inspect_prewarmed_handoff(tmp_path, cid)
    assert inspected["ok"] is True
    assert inspected["status"] == "verified"
    assert inspected["checks"] == {"markdown": True, "json": True}

    handoff_json_path = handoff_prewarm.handoff_cache_dir(tmp_path, cid) / "SHIFT_HANDOFF.json"
    handoff_data = json.loads(handoff_json_path.read_text(encoding="utf-8"))
    assert handoff_data["outgoing_cid"] == cid
    assert "s0" in handoff_data
    assert "receipt" in handoff_data
