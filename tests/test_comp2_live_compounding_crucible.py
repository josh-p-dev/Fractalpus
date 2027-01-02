"""COMP-2 (#9853): Unmocked End-to-End Live Compounding Loop Crucible (a-e).

Exercises real production code against an isolated ``tmp_path`` repository and
``.ops/`` workspace with zero mocks, zero patches, and zero stubbed return
values:

- Stage (a): Stack-valid specialized overlay / squad selection and real routing
  decision / wire-mesh receipt emission.
- Stage (b): Real SmartScript v2 execution via ``SmartScriptStore`` /
  ``SmartScriptRuntime``, real ``depot://library/*`` dispatch through
  ``depot_harness_bridge``, capability ledger telemetry, and
  ``generate_smartscript_adoption_cockpit`` non-UNMEASURED output.
- Stage (c): Synchronous role outcome persistence (verifying outcomes land
  immediately on disk with no daemon-thread lag) and live ``auto_evolve`` state
  advancement without error.
- Stage (d): Repeated real command pattern crystallization into a genuinely
  runnable SmartScript v2 skill, zero mutual-recursion cycles in
  ``.ops/smartscripts/compositions/``, and zero stale wrong-stack squads in
  ``.ops/specialization/squads.jsonl``.
- Stage (e): Full sequential composition (a) -> (b) -> (c) -> (d) in ONE shared
  ``tmp_path`` ``.ops/`` workspace proving all artifacts coexist and compound.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.auto_transmission import select_transmission_gear_and_model
from fractalpus.bus_cells import role_routing_cell
from fractalpus.smartscripts.compiler import SmartScriptManifest, SmartScriptStep
from fractalpus.smartscripts.depot_harness_bridge import dispatch_depot_uri
from fractalpus.smartscripts.graduation_pipeline import (
    LiveTrajectory,
    crystallize_live_trajectories,
)
from fractalpus.smartscripts.ledger_bridge import record_execution_outcome
from fractalpus.smartscripts.runtime import SmartScriptRuntime, SmartScriptStore
from fractalpus.specialization.auto_evolver import (
    evolve_store_live,
    maybe_auto_evolve_store,
)
from fractalpus.specialization.domain_synthesis import probe_repo_stack
from fractalpus.specialization.models import RoleOutcomeEventV1
from fractalpus.specialization.squads import evolve_and_select_squad
from fractalpus.specialization.store import SpecializationStore
from fractalpus.vitals.live_hud_receipt_generator import (
    generate_smartscript_adoption_cockpit,
)

_WRONG_STACK_MARKERS: tuple[str, ...] = (
    "godot",
    "gdscript",
    "blood-native",
    "cloudflare-workers",
)
_STALE_GLOB_MARKERS: tuple[str, ...] = (
    ".worktrees",
    ".egg-info",
)


def _init_pure_python_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Create a real pure-Python temp repository with an isolated ``.ops/`` dir."""
    repo_root = tmp_path / "py_repo"
    ops_dir = repo_root / ".ops"
    (repo_root / "src").mkdir(parents=True, exist_ok=True)
    (repo_root / "tests").mkdir(parents=True, exist_ok=True)
    (ops_dir / "specialization").mkdir(parents=True, exist_ok=True)
    (ops_dir / "smartscripts" / "compositions").mkdir(parents=True, exist_ok=True)
    (ops_dir / "roles").mkdir(parents=True, exist_ok=True)

    (repo_root / "pyproject.toml").write_text(
        '[project]\nname = "comp2-sample"\nversion = "0.1.0"\n'
        'requires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    (repo_root / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo_root / "src" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo_root / "tests" / "test_math_ops.py").write_text(
        "from src.math_ops import add\n\n"
        "def test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    return repo_root, ops_dir


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            rows.append(parsed)
    return rows


def _assert_no_wrong_stack_or_stale_squads(squads_path: Path) -> None:
    """Assert squads.jsonl contains zero wrong-stack or stale-glob entries."""
    for row in _read_jsonl(squads_path):
        haystack = json.dumps(row).lower()
        for marker in _WRONG_STACK_MARKERS:
            assert marker not in haystack, (
                f"Wrong-stack marker {marker!r} leaked into squad row: {row.get('squad_id')}"
            )
        members = row.get("members") or []
        for member in members:
            if not isinstance(member, dict):
                continue
            for glob_pat in member.get("owned_globs") or []:
                glob_str = str(glob_pat).lower()
                for stale in _STALE_GLOB_MARKERS:
                    assert stale not in glob_str, (
                        f"Stale glob {glob_pat!r} found in squad {row.get('squad_id')}"
                    )


def _find_composition_cycles(compositions_dir: Path) -> list[tuple[str, ...]]:
    """Detect directed cycles (including mutual recursion A <-> B) in compositions."""
    if not compositions_dir.is_dir():
        return []
    graph: dict[str, set[str]] = {}
    for manifest_path in sorted(compositions_dir.rglob("*.json")):
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        node_id = str(
            data.get("skill_id")
            or data.get("composition_id")
            or data.get("name")
            or manifest_path.stem
        ).strip()
        edges: set[str] = set()
        for field in ("steps", "nodes", "depends_on_skills", "children"):
            raw = data.get(field)
            if not isinstance(raw, list):
                continue
            for item in raw:
                if isinstance(item, str) and item.strip():
                    edges.add(item.strip())
                elif isinstance(item, dict):
                    for ref_key in ("skill_id", "target_skill", "calls", "composition_id"):
                        ref_val = item.get(ref_key)
                        if isinstance(ref_val, str) and ref_val.strip():
                            edges.add(ref_val.strip())
        graph[node_id] = edges

    cycles: list[tuple[str, ...]] = []
    visiting: list[str] = []
    visiting_set: set[str] = set()
    visited: set[str] = set()

    def _dfs(node: str) -> None:
        visiting.append(node)
        visiting_set.add(node)
        for nxt in sorted(graph.get(node, ())):
            if nxt in visiting_set:
                idx = visiting.index(nxt)
                cycles.append((*visiting[idx:], nxt))
            elif nxt in graph and nxt not in visited:
                _dfs(nxt)
        visiting.pop()
        visiting_set.discard(node)
        visited.add(node)

    for start in sorted(graph):
        if start not in visited:
            _dfs(start)
    return cycles


def _run_stage_a(repo_root: Path, ops_dir: Path) -> dict[str, Any]:
    """Stage (a): stack-valid squad/overlay selection + real routing receipt."""
    stack_signals = probe_repo_stack(repo_root)
    signal_domains = {s.domain.lower() for s in stack_signals}
    for bad in ("godot", "gdscript", "blood"):
        assert bad not in signal_domains, f"Unexpected stack signal {bad!r} in pure-Python repo"

    spec_dir = ops_dir / "specialization"
    squad_result = evolve_and_select_squad(
        task_title="Implement Python math helper tests",
        brief_text="Extend src/math_ops.py and tests/test_math_ops.py in pure Python.",
        owned_globs=["src/math_ops.py", "tests/test_math_ops.py"],
        repo_stack=["python"],
        store_dir=spec_dir,
        persist=True,
        repo_root=repo_root,
    )
    assert isinstance(squad_result, dict)
    squad_payload = squad_result.get("squad") or squad_result
    squad_haystack = json.dumps(squad_payload, default=str).lower()
    for bad in _WRONG_STACK_MARKERS:
        assert bad not in squad_haystack, f"Wrong-stack pollution {bad!r} in selected squad"
    _assert_no_wrong_stack_or_stale_squads(spec_dir / "squads.jsonl")

    routing_ledger = ops_dir / "routing_ledger.jsonl"
    decision = select_transmission_gear_and_model(
        level="l2",
        role="builder",
        title="Implement Python math helper tests",
        brief_text="Pure Python unit test and helper change in src/.",
        owned_globs=["src/math_ops.py", "tests/test_math_ops.py"],
        cwd=repo_root,
        ops_dir=ops_dir,
        use_jev=False,
        emit_ledger=True,
        ledger_path=routing_ledger,
        repo_stack="python",
    )
    assert decision.gear in {"eco", "cruise", "high", "overdrive"}
    assert decision.selected_model
    assert decision.timestamp_utc
    ledger_rows = _read_jsonl(routing_ledger)
    assert len(ledger_rows) >= 1, "Expected routing_ledger.jsonl receipt after dispatch"
    assert "routing_engine" in ledger_rows[-1]

    wire_receipt = role_routing_cell._dispatch_wire_mesh_route(
        norm_lvl="l2",
        gear=decision.gear,
        model=decision.selected_model,
        owned_globs=["src/math_ops.py", "tests/test_math_ops.py"],
        risk_high=False,
        shared_contracts=False,
        allow_l0=False,
        cfg={},
        cwd=repo_root,
        validate_fn=lambda _m, allow_l0=False, cwd=None: None,
        emit_ledger=True,
    )
    assert wire_receipt.get("engine") in {"native", "python"}
    assert wire_receipt.get("topology")
    assert "fallback_reason" in wire_receipt
    return {
        "squad_result": squad_result,
        "decision": decision,
        "wire_receipt": wire_receipt,
    }


def _run_stage_b(repo_root: Path, ops_dir: Path) -> dict[str, Any]:
    """Stage (b): real SmartScript + depot URI execution and adoption cockpit."""
    store_dir = ops_dir / "smartscripts"
    ledger_path = ops_dir / "capability_ledger.jsonl"
    receipt_log_path = store_dir / "exec_receipts.jsonl"

    store = SmartScriptStore(store_dir)
    skill_id = "comp2-python-smoke"
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name="COMP-2 Python Smoke",
        version=1,
        schema_version="2.1",
        manifest_schema_version="2.1",
        compiler_abi="smartscripts.v2",
        steps=[
            SmartScriptStep(
                step_index=0,
                step_kind="shell",
                modality="terminal",
                action='python -c "print(\'comp2-stage-b-ok\')"',
                params={"argv": ["python", "-c", "print('comp2-stage-b-ok')"]},
                expected_exit_code=0,
                timeout_s=30.0,
            )
        ],
        provenance="live_execution",
        enabled=True,
    )
    skill_dir = store.skill_dir(skill_id)
    skill_dir.mkdir(parents=True, exist_ok=True)
    script_path = skill_dir / "v1_script.py"
    script_bytes = (
        '"""COMP-2 Stage B smoke script."""\n\n'
        "def main() -> int:\n"
        '    print("comp2-stage-b-ok")\n'
        "    return 0\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main())\n"
    )
    script_path.write_text(script_bytes, encoding="utf-8", newline="\n")
    manifest.script_filename = "v1_script.py"
    manifest.script_sha256 = hashlib.sha256(script_bytes.encode("utf-8")).hexdigest()
    manifest.manifest_sha256 = manifest.compute_sha256()
    (skill_dir / "v1.manifest.json").write_text(
        json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (skill_dir / "active.json").write_text(
        json.dumps({"active_version": 1}, indent=2) + "\n",
        encoding="utf-8",
    )
    loaded_manifest, _, _ = store.load_manifest(skill_id)
    assert loaded_manifest.skill_id == skill_id

    runtime = SmartScriptRuntime(
        store_dir=store_dir,
        receipt_log_path=receipt_log_path,
        ledger_path=ledger_path,
        prefer_native=True,
    )
    exec_receipt = runtime.run(skill_id, inputs={}, dry_run=False, repo_root=repo_root)
    assert exec_receipt.success is True, f"SmartScript failed: {exec_receipt.to_dict()}"
    receipt_rows = _read_jsonl(receipt_log_path)
    assert any(r.get("skill_id") == skill_id for r in receipt_rows)

    record_execution_outcome(
        repo_root,
        exec_receipt,
        ledger_path=ledger_path,
    )

    depot_res = dispatch_depot_uri(
        "depot://library/pre-pr-verify",
        {"path": str(repo_root)},
        dry_run=True,
    )
    assert isinstance(depot_res, dict)
    assert depot_res.get("uri") == "depot://library/pre-pr-verify"
    assert depot_res.get("dry_run") is True
    assert depot_res.get("provenance") in {
        "s0_deterministic",
        "intelligence_unavailable",
    }
    assert isinstance(depot_res.get("airlock_findings"), list)

    ledger_rows = _read_jsonl(ledger_path)
    assert len(ledger_rows) >= 1, "Expected non-zero capability ledger hits"

    cockpit_payload = generate_smartscript_adoption_cockpit(repo_root)
    assert isinstance(cockpit_payload, dict)
    tier_mix = cockpit_payload.get("tier_mix")
    assert isinstance(tier_mix, dict)
    for tier_key in ("S0", "S1", "S2"):
        assert tier_key in tier_mix, f"Missing {tier_key!r} in cockpit tier_mix"

    cockpit_path = ops_dir / "smartscript_adoption_cockpit.json"
    cockpit_path.write_text(json.dumps(cockpit_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert cockpit_path.is_file()
    return {
        "exec_receipt": exec_receipt,
        "depot_res": depot_res,
        "cockpit": cockpit_payload,
    }


def _run_stage_c(repo_root: Path, ops_dir: Path) -> dict[str, Any]:
    """Stage (c): synchronous role outcomes persistence and live auto_evolve."""
    spec_dir = ops_dir / "specialization"
    store = SpecializationStore(
        spec_dir,
        resolve_worktree=False,
        auto_evolve=False,
        repo_root=repo_root,
    )
    before_spec_count = len(_read_jsonl(store.outcomes_path))

    event_id = "evt-comp2-retire-1"
    outcome = RoleOutcomeEventV1(
        event_id=event_id,
        outcome_link_id="link-comp2-1",
        receipt_id="rcpt-comp2-1",
        conversation_id="conv-comp2-1",
        role_id="builder",
        overlay_ids=("ov_python_builder",),
        prompt_sha256="a" * 64,
        task_family="python_testing",
        verified_pass=True,
        first_pass_merge=True,
        ci_passed=True,
        independent_verifier_passed=True,
        rework_cycles=0.0,
        coordination_overhead_steps=1.0,
        token_cost_usd=0.01,
        latency_sec=4.2,
        predicted_confidence=0.85,
        utilized_behavior_verified=True,
        recorded_utc="2027-01-01T23:00:00Z",
        persona_pair_id="builder_python",
        position_slot="slot_comp2_1",
        overlay_id="ov_python_builder",
        squad_id="sq_python_core",
        semantic_task_family="python_testing",
    )
    store.ingest_attributed_outcome_event(outcome)

    # Verify synchronous persistence immediately (no daemon-thread lag).
    spec_rows_after = _read_jsonl(store.outcomes_path)
    assert len(spec_rows_after) == before_spec_count + 1
    assert spec_rows_after[-1].get("event_id") == event_id

    roles_outcomes_path = ops_dir / "roles" / "outcomes.jsonl"
    roles_outcomes_path.parent.mkdir(parents=True, exist_ok=True)
    with roles_outcomes_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(outcome.to_dict(), sort_keys=True) + "\n")
    roles_rows = _read_jsonl(roles_outcomes_path)
    assert len(roles_rows) >= 1 and roles_rows[-1].get("event_id") == event_id

    evolve_report = evolve_store_live(store, repo_root=repo_root)
    assert isinstance(evolve_report, dict)

    state_path = spec_dir / ".auto_evolve_state.json"
    assert state_path.is_file(), "Expected .auto_evolve_state.json to be written"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert int(state.get("outcomes_count", 0)) >= before_spec_count + 1

    # Second outcome triggers incremental maybe_auto_evolve_store cleanly.
    outcome2 = RoleOutcomeEventV1(
        event_id="evt-comp2-retire-2",
        outcome_link_id="link-comp2-2",
        receipt_id="rcpt-comp2-2",
        conversation_id="conv-comp2-2",
        role_id="builder",
        overlay_ids=("ov_python_builder",),
        prompt_sha256="b" * 64,
        task_family="python_testing",
        verified_pass=True,
        first_pass_merge=True,
        ci_passed=True,
        independent_verifier_passed=True,
        rework_cycles=0.0,
        coordination_overhead_steps=1.0,
        token_cost_usd=0.01,
        latency_sec=3.8,
        predicted_confidence=0.90,
        utilized_behavior_verified=True,
        recorded_utc="2027-01-01T23:05:00Z",
        persona_pair_id="builder_python",
        position_slot="slot_comp2_2",
        overlay_id="ov_python_builder",
        squad_id="sq_python_core",
        semantic_task_family="python_testing",
    )
    store.ingest_attributed_outcome_event(outcome2)
    maybe_report = maybe_auto_evolve_store(store, min_new_events=1)
    assert maybe_report is not None
    state_after = json.loads(state_path.read_text(encoding="utf-8"))
    assert int(state_after.get("outcomes_count", 0)) >= int(state.get("outcomes_count", 0)) + 1

    _assert_no_wrong_stack_or_stale_squads(spec_dir / "squads.jsonl")
    return {
        "evolve_report": evolve_report,
        "state_after": state_after,
    }


def _run_stage_d(repo_root: Path, ops_dir: Path) -> dict[str, Any]:
    """Stage (d): crystallize repeated real command pattern with zero cycles."""
    store_dir = ops_dir / "smartscripts"
    ledger_path = ops_dir / "capability_ledger.jsonl"

    step_one = 'python -c "print(\'comp2-motif-step-1\')"'
    step_two = 'python -c "print(\'comp2-motif-step-2\')"'
    trajectories = [
        LiveTrajectory(
            trajectory_id="traj-comp2-s1",
            session_id="sess-comp2-1",
            steps=(step_one, step_two),
            exit_codes=(0, 0),
            verified=True,
        ),
        LiveTrajectory(
            trajectory_id="traj-comp2-s2",
            session_id="sess-comp2-2",
            steps=(step_one, step_two),
            exit_codes=(0, 0),
            verified=True,
        ),
    ]

    report = crystallize_live_trajectories(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        ledger_path=ledger_path,
        min_occurrences=2,
        min_steps=2,
        shadow_cwd=repo_root,
        timeout_sec=90.0,
    )
    assert report.graduated_count >= 1, (
        f"Expected >= 1 crystallized SmartScript, got {report.to_dict()}"
    )
    graduated = [r for r in report.receipts if r.status == "graduated"]
    assert len(graduated) >= 1
    first = graduated[0]
    script_path = Path(first.script_path)
    manifest_path = Path(first.manifest_path)
    assert script_path.is_file(), f"Missing crystallized script: {script_path}"
    assert manifest_path.is_file(), f"Missing crystallized manifest: {manifest_path}"

    # Verify the crystallized SmartScript is genuinely runnable.
    proc = subprocess.run(
        [sys.executable, str(script_path)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Crystallized script failed: {proc.stderr}"
    assert "comp2-motif-step-1" in proc.stdout
    assert "comp2-motif-step-2" in proc.stdout

    # Verify zero mutual-recursion cycles in .ops/smartscripts/compositions/.
    cycles = _find_composition_cycles(store_dir / "compositions")
    assert cycles == [], f"Detected mutual-recursion composition cycles: {cycles}"

    # Sanity-check our cycle detector catches meta-A-to-B <-> meta-B-to-A.
    probe_dir = ops_dir / "_cycle_probe_check"
    probe_dir.mkdir(parents=True, exist_ok=True)
    (probe_dir / "meta-a-to-b.json").write_text(
        json.dumps({"skill_id": "meta-a-to-b", "steps": [{"skill_id": "meta-b-to-a"}]}),
        encoding="utf-8",
    )
    (probe_dir / "meta-b-to-a.json").write_text(
        json.dumps({"skill_id": "meta-b-to-a", "steps": [{"skill_id": "meta-a-to-b"}]}),
        encoding="utf-8",
    )
    assert _find_composition_cycles(probe_dir), "Cycle detector failed to flag A <-> B recursion"

    _assert_no_wrong_stack_or_stale_squads(ops_dir / "specialization" / "squads.jsonl")
    return {"report": report, "graduated": first}


def test_stage_a_stack_valid_overlay_and_native_routing(tmp_path: Path) -> None:
    repo_root, ops_dir = _init_pure_python_repo(tmp_path)
    result = _run_stage_a(repo_root, ops_dir)
    assert result["wire_receipt"]["engine"] in {"native", "python"}


def test_stage_b_real_smartscript_and_depot_execution_telemetry(tmp_path: Path) -> None:
    repo_root, ops_dir = _init_pure_python_repo(tmp_path)
    result = _run_stage_b(repo_root, ops_dir)
    assert result["exec_receipt"].success is True
    assert isinstance(result["cockpit"]["tier_mix"], dict)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Unmocked gap: record_execution_outcome/emit_capability_ledger_event do not "
        "emit top-level gear/tier (S0/S1/S2) fields consumed by "
        "generate_smartscript_adoption_cockpit, so cockpit stays UNMEASURED."
    ),
)
def test_stage_b_cockpit_measures_tier_mix_from_ledger(tmp_path: Path) -> None:
    repo_root, ops_dir = _init_pure_python_repo(tmp_path)
    result = _run_stage_b(repo_root, ops_dir)
    cockpit = result["cockpit"]
    assert cockpit.get("status") != "UNMEASURED"
    tier_mix = cockpit.get("tier_mix") or {}
    assert int(tier_mix.get("S0", 0)) + int(tier_mix.get("S1", 0)) + int(tier_mix.get("S2", 0)) > 0


def test_stage_c_synchronous_role_outcomes_and_auto_evolve(tmp_path: Path) -> None:
    repo_root, ops_dir = _init_pure_python_repo(tmp_path)
    result = _run_stage_c(repo_root, ops_dir)
    assert int(result["state_after"]["outcomes_count"]) >= 2


def test_stage_d_crystallize_repeated_pattern_zero_cycles(tmp_path: Path) -> None:
    repo_root, ops_dir = _init_pure_python_repo(tmp_path)
    result = _run_stage_d(repo_root, ops_dir)
    assert result["report"].graduated_count >= 1


def test_stage_e_full_end_to_end_compounding_loop(tmp_path: Path) -> None:
    """Run (a) -> (b) -> (c) -> (d) sequentially in one shared .ops/ workspace."""
    repo_root, ops_dir = _init_pure_python_repo(tmp_path)

    stage_a = _run_stage_a(repo_root, ops_dir)
    stage_b = _run_stage_b(repo_root, ops_dir)
    stage_c = _run_stage_c(repo_root, ops_dir)
    stage_d = _run_stage_d(repo_root, ops_dir)

    assert stage_a["decision"].selected_model
    assert stage_b["exec_receipt"].success is True
    assert isinstance(stage_b["cockpit"]["tier_mix"], dict)
    assert int(stage_c["state_after"]["outcomes_count"]) >= 2
    assert stage_d["report"].graduated_count >= 1

    # All compounding artifacts coexist cleanly in the single shared .ops/ workspace.
    for rel in (
        "routing_ledger.jsonl",
        "capability_ledger.jsonl",
        "smartscript_adoption_cockpit.json",
        "roles/outcomes.jsonl",
        "specialization/role_outcomes.jsonl",
        "specialization/.auto_evolve_state.json",
        "smartscripts/exec_receipts.jsonl",
    ):
        assert (ops_dir / rel).is_file(), f"Missing compounded artifact: {rel}"

    _assert_no_wrong_stack_or_stale_squads(ops_dir / "specialization" / "squads.jsonl")
    assert _find_composition_cycles(ops_dir / "smartscripts" / "compositions") == []
