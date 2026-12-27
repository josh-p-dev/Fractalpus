"""Behavioral verification for Stage 4 S4-5 hot-hub Strangler-Fig decomposition (#2579)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import importlib
import json

import pytest

from fractalpus.architect.contention_radar import scan_contention
from fractalpus.smartscripts import __main__ as smartscripts_cli
from fractalpus.smartscripts import runtime as runtime_mod
from fractalpus.smartscripts import runtime_cells
from fractalpus.smartscripts.compiler import (
    InputParamSpec,
    SmartScriptManifest,
    SmartScriptStep,
)
import hashlib
from fractalpus.smartscripts.runtime import (
    FAILURE_CLASS_EXECUTION,
    FAILURE_CLASS_POST_COMMIT_NONFATAL,
    FAILURE_CLASS_STRUCTURAL_DRIFT,
    FAILURE_CLASS_TRANSIENT,
    QUARANTINE_FAILURE_THRESHOLD,
    SmartScriptRuntime,
    SmartScriptStore,
    _RUNNABLE_HEALTH_STATES,
    classify_execution_failure,
    is_half_open_probe_due,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

# Baseline contention scores recorded pre-split in plan.md (#2579)
BASELINE_HUB_SCORES: dict[str, float] = {
    "fractalpus-native/oracle_rsi/counterfactual_ledger.blood": 63.15,
    "fractalpus-native/bus_comms/bus_lifecycle.blood": 61.37,
    "fractalpus-native/quality_gates/falsify.blood": 52.27,
    "fractalpus-native/bus_comms/jev_client.blood": 49.55,
    "fractalpus-native/mcp/octopus_tools.blood": 48.20,
    "fractalpus-native/bus_comms/connect_rpc.blood": 46.73,
    "fractalpus/smartscripts/runtime.py": 46.13,
}

SPLIT_FILE_GLOBS: tuple[str, ...] = (
    "fractalpus/smartscripts/runtime.py",
    "fractalpus/smartscripts/runtime_cells/*.py",
    "fractalpus-native/oracle_rsi/counterfactual_ledger.blood",
    "fractalpus-native/oracle_rsi/counterfactual_*.blood",
    "fractalpus-native/bus_comms/bus_lifecycle.blood",
    "fractalpus-native/bus_comms/lifecycle_*.blood",
    "fractalpus-native/quality_gates/falsify.blood",
    "fractalpus-native/quality_gates/falsify_*.blood",
    "fractalpus-native/bus_comms/jev_client.blood",
    "fractalpus-native/bus_comms/jev_*.blood",
    "fractalpus-native/mcp/octopus_tools.blood",
    "fractalpus-native/mcp/octopus_tools_*.blood",
    "fractalpus-native/bus_comms/connect_rpc.blood",
    "fractalpus-native/bus_comms/connect_rpc_*.blood",
)

# Pre-existing untouched sibling test files matched by *_*.blood globs
PREEXISTING_EXCLUDED: frozenset[str] = frozenset({
    "fractalpus-native/oracle_rsi/counterfactual_tests.blood",
    "fractalpus-native/bus_comms/lifecycle_tests.blood",
})


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def test_decomposed_hubs_and_split_modules_stay_under_loc_ceilings() -> None:
    runtime_facade = REPO_ROOT / "fractalpus" / "smartscripts" / "runtime.py"
    assert _line_count(runtime_facade) < 500, "runtime.py must remain a <500 LOC facade"

    checked: set[Path] = set()
    for pattern in SPLIT_FILE_GLOBS:
        matches = sorted(REPO_ROOT.glob(pattern))
        assert matches, f"Expected split files matching {pattern}"
        for path in matches:
            rel_posix = path.relative_to(REPO_ROOT).as_posix()
            if rel_posix in PREEXISTING_EXCLUDED:
                continue
            checked.add(path)
            lines = _line_count(path)
            assert lines < 900, f"{rel_posix} has {lines} LOC (ceiling <900)"

    for hub_rel in BASELINE_HUB_SCORES:
        hub_path = REPO_ROOT / hub_rel
        assert hub_path in checked or hub_path.is_file()
        assert _line_count(hub_path) < 900, f"{hub_rel} exceeds 900 LOC"


def test_runtime_facade_reexports_all_symbols_and_compat_helpers() -> None:
    mod = importlib.import_module("fractalpus.smartscripts.runtime")
    assert mod.__all__, "runtime.__all__ must not be empty"
    for name in mod.__all__:
        assert hasattr(mod, name), f"Missing __all__ export {name!r} on runtime facade"
        assert getattr(mod, name) is not None

    assert _RUNNABLE_HEALTH_STATES == runtime_cells._RUNNABLE_HEALTH_STATES
    assert "healthy" in _RUNNABLE_HEALTH_STATES
    assert QUARANTINE_FAILURE_THRESHOLD >= 1
    assert hasattr(mod, "os"), "runtime.os must stay exposed for monkeypatch compatibility"
    for compat_name in (
        "_atomic_write_json",
        "_discover_versions",
        "_dispatch_state",
        "_normalize_legacy_manifest_dict",
        "_resolve_placeholder",
        "emit_deopt_bailout",
    ):
        assert hasattr(mod, compat_name), f"Missing compatibility symbol {compat_name!r}"


def test_smartscript_store_and_runtime_execute_real_skill_and_record_receipt(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store_dir = tmp_path / "smartscripts"
    store = SmartScriptStore(store_dir, include_builtin=False)

    with pytest.raises(ValueError, match="traversal"):
        store.skill_dir("../escape")

    skill_id = "s4_5_smoke_calc"
    skill_dir = store.skill_dir(skill_id)
    skill_dir.mkdir(parents=True)

    script_path = skill_dir / "v1_script.py"
    script_bytes = b"# s4-5 smoke skill\n"
    script_path.write_bytes(script_bytes)

    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name="s4_5_smoke_calc",
        version=1,
        input_schema=[InputParamSpec(name="x", param_type="int", required=True)],
        steps=[
            SmartScriptStep(
                step_index=0,
                step_kind="python_callable",
                modality="python",
                action="double_value",
                params={"value": "{{x}}"},
            )
        ],
        enabled=True,
        provenance="live_execution",
        script_filename=script_path.name,
        script_sha256=hashlib.sha256(script_bytes).hexdigest(),
    )
    manifest.manifest_sha256 = manifest.compute_sha256()
    manifest_path = skill_dir / "v1.manifest.json"
    manifest_path.write_text(
        json.dumps(manifest.to_dict(), indent=2),
        encoding="utf-8",
    )
    (skill_dir / "active.json").write_text(
        json.dumps({"active_version": 1, "enabled": True}, indent=2),
        encoding="utf-8",
    )

    listed = store.list_skills()
    assert [entry["skill_id"] for entry in listed] == [skill_id]

    cli_rc = smartscripts_cli.main(["list", "--store-dir", str(store_dir), "--json"])
    assert cli_rc == 0
    cli_payload = json.loads(capsys.readouterr().out)
    cli_ids = [item["skill_id"] for item in cli_payload.get("data", [])]
    assert skill_id in cli_ids

    def double_value(value: int) -> dict[str, int]:
        return {"doubled": int(value) * 2}

    runtime = SmartScriptRuntime(
        store_dir=store_dir,
        callable_registry={"double_value": double_value},
    )
    rendered = runtime.render_step_params(
        {"val": "{{x}}", "prev": "{{steps.0.outputs.doubled}}"},
        {"x": 7},
        [{"outputs": {"doubled": 14}}],
    )
    assert rendered == {"val": 7, "prev": 14}

    receipt = runtime.run(skill_id, {"x": 21}, require_live_provenance=False)
    assert receipt.success is True, f"Expected success, got fallback={receipt.fallback_reason!r} err={receipt.error_details!r}"
    assert receipt.outputs.get("doubled") == 42
    assert runtime.receipt_log_path.is_file()

    missing = runtime.run("nonexistent_s4_5_skill", {}, require_live_provenance=False)
    assert missing.success is False
    assert missing.fallback_reason


def test_failure_classifier_and_half_open_probe_behavior() -> None:
    assert (
        classify_execution_failure(exit_code=124, stderr="Command timed out")
        == FAILURE_CLASS_TRANSIENT
    )
    assert (
        classify_execution_failure(
            exit_code=1,
            stderr="cannot delete branch: used by worktree",
            outputs={"already_merged": True},
            failed_step_index=2,
            commit_point_index=1,
        )
        == FAILURE_CLASS_POST_COMMIT_NONFATAL
    )
    assert (
        classify_execution_failure(exit_code=2, stderr="unrecognized arguments: --bogus")
        == FAILURE_CLASS_STRUCTURAL_DRIFT
    )
    assert (
        classify_execution_failure(exit_code=1, stderr="unexpected boom")
        == FAILURE_CLASS_EXECUTION
    )

    now = datetime.now(timezone.utc)
    old_ts = (now - timedelta(minutes=45)).isoformat()
    recent_ts = (now - timedelta(minutes=5)).isoformat()
    assert is_half_open_probe_due({"health_state": "degraded", "last_failure_utc": old_ts}, now_utc=now)
    assert not is_half_open_probe_due(
        {"health_state": "degraded", "last_failure_utc": recent_ts}, now_utc=now
    )
    assert not is_half_open_probe_due(
        {"health_state": "quarantined", "last_failure_utc": old_ts}, now_utc=now
    )


def test_live_contention_radar_confirms_hubs_exited_top_15_and_dropped() -> None:
    report = scan_contention(REPO_ROOT, top_n=15)
    top_paths = {item["path"] for item in report["top_locks"]}

    for hub_rel, baseline_score in BASELINE_HUB_SCORES.items():
        assert hub_rel not in top_paths, (
            f"Decomposed hub {hub_rel} is still in top 15 contention locks"
        )
        assert _line_count(REPO_ROOT / hub_rel) < 900
        # Every top-15 lock remaining has a score; confirm decomposed hubs are strictly below top_15 floor
        if report["top_locks"]:
            floor = min(item["contention_score"] for item in report["top_locks"])
            assert floor < baseline_score or hub_rel not in top_paths

    # Also verify via full top_n that each decomposed hub's actual contention score dropped sharply
    full_report = scan_contention(REPO_ROOT, top_n=report["files_scanned"])
    by_path = {item["path"]: item for item in full_report["top_locks"]}
    for hub_rel, baseline_score in BASELINE_HUB_SCORES.items():
        assert hub_rel in by_path, f"{hub_rel} missing from contention scan"
        rec = by_path[hub_rel]
        assert rec["lines"] < 900
        assert rec["contention_score"] < baseline_score - 10.0, (
            f"{hub_rel} score {rec['contention_score']} did not drop >=10 pts "
            f"below baseline {baseline_score}"
        )
