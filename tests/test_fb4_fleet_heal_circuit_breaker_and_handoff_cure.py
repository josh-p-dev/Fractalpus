"""Behavioral tests for FB-4 (#9865): fleet_heal circuit breaker, downstream-feedback bindings, capped handoffs, UTF-8 BOM, and tablets_federated init."""

from __future__ import annotations

import importlib
import inspect
import json
import os
import time
from pathlib import Path

from fractalpus.autopilot.heartbeat_cells.rotation import _RotationMixin
from fractalpus.capsules.handoff import (
    MAX_HANDOFF_JSON_BYTES,
    MAX_HANDOFF_MD_BYTES,
    reap_orphaned_staleness_locks,
)
from fractalpus.consolidation.full_session_handoff_organ import (
    cap_handoff_json_payload,
    cap_handoff_markdown,
    synthesize_lossless_shift_handoff,
)
from fractalpus.rsi.consult import _safe_load_json
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
)
from fractalpus.smartscripts.drift_recompiler import (
    _DRIFT_COOLDOWN_FILENAME,
    DRIFT_MISSING_TARGET_SYMBOL,
    recompile_drifted_pack,
)
from fractalpus.smartscripts.fleet_pack_healer import (
    _FLEET_RECOMPILE_STATE_FILENAME,
    heal_fleet_smartscripts,
)
from fractalpus.smartscripts.pack_loader import execute_bundled_pack

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_missing_symbol_pack(
    store_dir: Path,
    skill_id: str,
    *,
    module_name: str = "nonexistent_fb4_missing_mod_xyz",
    version: int = 1,
) -> Path:
    pack_dir = store_dir / skill_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    script_text = "import sys\nsys.exit(0)\n"
    script_name = f"v{version}.py"
    manifest_name = f"v{version}.manifest.json"
    (pack_dir / script_name).write_text(script_text, encoding="utf-8")
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=f"fb4 missing symbol {skill_id}",
        version=version,
        schema_version="2.1",
        manifest_schema_version="2.1",
        script_filename=script_name,
        script_sha256=_sha256_hex(script_text),
        steps=[
            SmartScriptStep(
                step_index=0,
                step_kind="python_callable",
                modality="python",
                action=f"{module_name}:run",
                params={"module": module_name, "callable": "run"},
            )
        ],
    )
    manifest.manifest_sha256 = manifest.compute_sha256()
    (pack_dir / manifest_name).write_text(
        json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (pack_dir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "active_version": version,
                "versions": [version],
                "script_sha256": manifest.script_sha256,
                "manifest_sha256": manifest.manifest_sha256,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return pack_dir


def test_post_recompile_convergence_circuit_breaker_trips_within_two_attempts(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    skill_id = "fb4-nonconverging-pack"
    pack_dir = _write_missing_symbol_pack(store_dir, skill_id)

    # Even with threshold=2 and a runner returning exit 0, persistent missing_target_symbol
    # must NOT clear cooldown and must trip the circuit breaker within <= 2 attempts.
    first = recompile_drifted_pack(
        store_dir,
        skill_id,
        repo_root=tmp_path,
        shadow_runner=lambda _p, _m: 0,
        cooldown_s=60.0,
        circuit_breaker_threshold=2,
        now_ts=1000.0,
    )
    assert DRIFT_MISSING_TARGET_SYMBOL in first.drift_kinds
    cd_path = pack_dir / _DRIFT_COOLDOWN_FILENAME
    assert cd_path.is_file()
    cd1 = json.loads(cd_path.read_text(encoding="utf-8"))
    assert cd1["non_converging_attempts"] == 1
    assert cd1["error_signature"]

    # Second attempt after cooldown expires trips the circuit breaker and quarantines.
    second = recompile_drifted_pack(
        store_dir,
        skill_id,
        repo_root=tmp_path,
        shadow_runner=lambda _p, _m: 0,
        cooldown_s=60.0,
        circuit_breaker_threshold=2,
        now_ts=2000.0,
    )
    assert second.promoted is False
    assert second.skipped_quarantined is True
    assert "circuit_breaker_open" in second.error
    cd2 = json.loads(cd_path.read_text(encoding="utf-8"))
    assert cd2["circuit_open"] is True

    # Fleet healer honors the open circuit breaker and skips recompiling on subsequent ticks.
    report = heal_fleet_smartscripts(tmp_path, store_dir=store_dir)
    assert report.recompiled == []
    assert report.recompile_failed == []
    assert report.receipt_path is not None
    assert not (store_dir / _FLEET_RECOMPILE_STATE_FILENAME).exists()


def test_downstream_feedback_pack_stage_bindings_match_entrypoints(tmp_path: Path) -> None:
    pack_path = REPO_ROOT / "smartscripts" / "packs" / "downstream-feedback.smartscript.json"
    pack_data = json.loads(pack_path.read_text(encoding="utf-8"))
    stages_by_id = {stage["id"]: stage for stage in pack_data["stages"]}

    stage1 = stages_by_id["stage_1_context_and_interview"]
    stage4 = stages_by_id["stage_4_save_local_draft"]

    assert "repo_root" in stage1["parameters"]
    assert stage1["parameters"]["repo_root"]["required"] is True
    assert "repo_root" in stage4["parameters"]
    assert "draft" in stage4["parameters"]
    assert stage4["parameters"]["repo_root"]["required"] is True
    assert stage4["parameters"]["draft"]["required"] is True

    # Verify declared parameter names match actual callable signatures.
    for stage in (stage1, stage4):
        mod_name, attr_name = stage["entrypoint"].split(":", 1)
        fn = getattr(importlib.import_module(mod_name), attr_name)
        sig_params = set(inspect.signature(fn).parameters.keys())
        declared = set(stage["parameters"].keys())
        assert declared.issubset(sig_params), f"{stage['id']}: {declared} not in {sig_params}"

    # Execute stage 1 and stage 4 end-to-end against a clean tmp repo.
    subset_pack = {**pack_data, "stages": [stage1, stage4]}
    exec_res = execute_bundled_pack(
        pack_path,
        subset_pack,
        inputs={
            "repo_root": tmp_path,
            "draft": {
                "title": "FB-4 binding check",
                "markdown": "# Feedback Draft\n\nVerified clean.\n",
                "verification": {"passed": True},
            },
        },
    )
    assert exec_res["ok"] is True
    assert [s["status"] for s in exec_res["stages"]] == ["ok", "ok"]


def test_handoff_caps_staleness_lock_reaper_and_rotation_thresholds(tmp_path: Path) -> None:
    oversized_md = ("# Header\n\n" + ("alpha beta gamma delta epsilon line\n" * 4000))
    assert len(oversized_md.encode("utf-8")) > MAX_HANDOFF_MD_BYTES
    capped_md = cap_handoff_markdown(oversized_md, max_bytes=MAX_HANDOFF_MD_BYTES)
    assert len(capped_md.encode("utf-8")) <= MAX_HANDOFF_MD_BYTES
    assert "Truncated to stay within" in capped_md

    oversized_payload = {
        "schema_version": "FullSessionHandoffV1",
        "outgoing_cid": "cid-fb4-cap",
        "s0": {
            "total_records_harvested": 500,
            "anchor_digest": "deadbeef",
            "verbatim_user_turns": [
                {"step_index": i, "text": "x" * 2000} for i in range(120)
            ],
            "step_index_map": [{"step_index": i, "type": "TOOL"} for i in range(800)],
            "planner_actions": [{"step_index": i, "text": "y" * 500} for i in range(200)],
            "tool_errors": [],
            "hook_denials": [],
            "escaped_detections": [],
            "extra_context": {"blob": "z" * 20000},
        },
        "s2": {
            "executive_summary": "summary " * 200,
            "behavioral_post_mortem": [],
            "architectural_decisions": [],
            "rejected_dead_ends": [],
            "live_state_and_checklist": [],
        },
        "s1": {"status": "disabled", "passed": True, "answers": {}, "repair_reasons": []},
        "receipt": {},
    }
    capped_payload = cap_handoff_json_payload(oversized_payload, max_bytes=MAX_HANDOFF_JSON_BYTES)
    encoded_json = (json.dumps(capped_payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    assert len(encoded_json) <= MAX_HANDOFF_JSON_BYTES
    assert capped_payload["truncated_for_size_cap"] is True

    # End-to-end synthesize_lossless_shift_handoff caps files and completes in < 2s.
    tr_dir = tmp_path / "logs"
    tr_dir.mkdir(parents=True)
    lines = [
        json.dumps(
            {
                "step_index": i,
                "type": "USER_INPUT",
                "source": "USER",
                "content": f"<USER_REQUEST>turn {i} " + ("payload " * 250) + "</USER_REQUEST>",
            }
        )
        for i in range(80)
    ]
    (tr_dir / "transcript.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    stale_lock = ops_dir / "orphan.staleness.lock"
    stale_lock.write_text("", encoding="utf-8")
    old_mtime = time.time() - 600.0
    os.utime(stale_lock, (old_mtime, old_mtime))

    fresh_lock = ops_dir / "active.staleness.lock"
    fresh_lock.write_text("", encoding="utf-8")

    t0 = time.perf_counter()
    res = synthesize_lossless_shift_handoff(
        "cid-fb4-e2e",
        tmp_path / "out",
        transcript_dir=tr_dir,
        repo_root=tmp_path,
        live_s2=False,
        live_s1=False,
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0
    assert Path(res["handoff_md_path"]).stat().st_size <= MAX_HANDOFF_MD_BYTES
    assert Path(res["handoff_json_path"]).stat().st_size <= MAX_HANDOFF_JSON_BYTES
    assert not stale_lock.exists()
    assert fresh_lock.exists()

    removed = reap_orphaned_staleness_locks(ops_dir, max_age_seconds=0.0)
    assert str(fresh_lock) in removed
    assert not fresh_lock.exists()

    # Rotation thresholds align with shift_budgets from config (not hardcoded 0.32 / 0.40).
    class _DummyRotation(_RotationMixin):
        def __init__(self, root: Path) -> None:
            self.repo_root = root

    cfg_budgets = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))[
        "shift_budgets"
    ]
    expected_yellow = float(cfg_budgets["yellow_context_pct"])
    expected_red = float(cfg_budgets["red_context_pct"])
    cfg_root = tmp_path / "cfg_repo"
    cfg_ops = cfg_root / ".ops"
    cfg_ops.mkdir(parents=True)
    (cfg_ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "shift_budgets": {
                    "yellow_context_pct": expected_yellow,
                    "red_context_pct": expected_red,
                }
            }
        ),
        encoding="utf-8",
    )

    dummy = _DummyRotation(cfg_root)
    budgets = dummy._resolve_shift_budgets_for_level("L0")
    assert budgets["yellow_context_pct"] == expected_yellow
    assert budgets["red_context_pct"] == expected_red


def test_rsi_consult_decodes_utf8_bom_json(tmp_path: Path) -> None:
    bom_file = tmp_path / "bom.json"
    bom_file.write_bytes(b'\xef\xbb\xbf{"ok": true, "source": "bom_test"}\n')
    parsed = _safe_load_json(bom_file)
    assert parsed == {"ok": True, "source": "bom_test"}


def test_tablets_federated_package_imports_with_file() -> None:
    mod = importlib.import_module("fractalpus.tablets_federated")
    assert mod.__file__ is not None
    assert Path(mod.__file__).name == "__init__.py"
    assert hasattr(mod, "DomainPackTablet")
    assert hasattr(mod, "scrub_tablet_payload")
