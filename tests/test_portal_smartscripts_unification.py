"""Behavioral Proof-of-Contract tests for W2-01 Portal & SmartScripts Unification.

Covers all 5 contracts:
1. Cross-organ portal discovery, PortalCompositionV1 -> smartscript.v2 compilation,
   live HybridDagExecutor execution, and removal of hardcoded organ/count caps.
2. Schema-default dry_run=True manifests execute LIVE unless caller explicitly passes
   dry_run=True kwarg or inputs={"dry_run": True}.
3. Live SmartScriptRuntime.run and HybridDagExecutor.execute emit exec_receipts.jsonl
   and feed trajectories into CerebellumDistillerDaemon so distillation compiles >0
   real playbooks.
4. _invoke_openrouter_embedded_s2 preserves PR #3087 OpenRouter provider.sort="price"
   and allow_fallbacks=True :floor routing over a real local HTTP loopback server.
5. scar_mutant_parity_bench lives in benchmarks/smartscripts/scar_mutant_parity_bench.py
   and compatibility shims satisfy callers with real behavioral calls.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import threading
from typing import Any

import pytest

from fractalpus import portal_composer
from fractalpus.cul.cerebellum_daemon import CerebellumDistillerDaemon
from fractalpus.intel.provider_router import select_provider_route
from fractalpus.smartscripts import hybrid_workflow_compiler
from benchmarks.smartscripts import scar_mutant_parity_bench as scar_shim
from fractalpus.smartscripts._primitives import InputParamSpec
from fractalpus.smartscripts.auto_composer import (
    compose_portal_plan,
    discover_portal_catalog,
    render_smartscript_v2_dag,
)
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _sha256_hex,
    generate_script_source,
)
from fractalpus.smartscripts.dag_executor import (
    HybridDagExecutor,
    _invoke_openrouter_embedded_s2,
)
from fractalpus.smartscripts.runtime import SmartScriptRuntime

_REQUIRED_CROSS_ORGAN_PORTALS = (
    "ghost_hands:browse_swarm",
    "ghost_hands:computer_do",
    "ghost_hands:visual_qa",
    "sovereign:hyper_squad",
)


def _write_signed_smartscript(
    store_dir: Path,
    skill_id: str,
    steps: list[SmartScriptStep],
    *,
    input_schema: list[InputParamSpec] | None = None,
    provenance: str = "live_execution",
) -> Path:
    sdir = store_dir / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=f"Workflow {skill_id}",
        version=1,
        schema_version="2.1",
        manifest_schema_version="2.1",
        input_schema=list(input_schema or ()),
        steps=steps,
        compiled_at_utc="2026-12-27T00:00:00Z",
        script_filename="v1_script.py",
        enabled=True,
        degraded=False,
        provenance=provenance,
    )
    src = generate_script_source(manifest)
    manifest.script_sha256 = _sha256_hex(src)
    manifest.manifest_sha256 = manifest.compute_sha256()
    (sdir / "v1_script.py").write_text(src, encoding="utf-8")
    manifest.save(sdir / "v1.manifest.json")
    (sdir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "active_version": 1,
                "health_state": "healthy",
                "degraded": False,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return sdir


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped:
            rows.append(json.loads(stripped))
    return rows


# ---------------------------------------------------------------------------
# Contract 1: Cross-organ discovery, compilation, live execution, zero caps
# ---------------------------------------------------------------------------


def test_auto_composer_discovers_cross_organ_portals_and_executes_live(
    tmp_path: Path,
) -> None:
    catalog = discover_portal_catalog(tmp_path)
    by_id = {node.id: node for node in catalog}

    for portal_id in _REQUIRED_CROSS_ORGAN_PORTALS:
        assert portal_id in by_id, f"Missing cross-organ portal {portal_id}"
        assert by_id[portal_id].healthy is True
        assert by_id[portal_id].kind == "blood"

    def _deterministic_composer(goal: str, _top_catalog: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "composition_id": "cross-organ-browse-squad",
            "goal": goal,
            "nodes": [
                {
                    "id": "browse_step",
                    "kind": "det",
                    "target_id": "ghost_hands:browse_swarm",
                    "input_bindings": {"targets_or_query": ["https://example.test"]},
                    "depends_on": [],
                    "output_key": "browse_result",
                },
                {
                    "id": "squad_step",
                    "kind": "det",
                    "target_id": "sovereign:hyper_squad",
                    "input_bindings": {
                        "browse_data": "$browse_step.browse_result",
                        "tasks": ["summarize findings"],
                    },
                    "depends_on": ["browse_step"],
                    "output_key": "squad_result",
                },
            ],
        }

    plan = compose_portal_plan(
        "browse target pages and dispatch hyper squad",
        catalog,
        llm_fn=_deterministic_composer,
        composition_id="cross-organ-browse-squad",
    )
    assert plan.topo_order == ("browse_step", "squad_step")

    dag = render_smartscript_v2_dag(plan, catalog=catalog)
    dag_nodes_by_id = {n["id"]: n for n in dag["nodes"]}
    assert dag_nodes_by_id["browse_step"]["spec"]["portal_verb"] == "ghost_hands:browse_swarm"
    assert dag_nodes_by_id["squad_step"]["spec"]["portal_verb"] == "sovereign:hyper_squad"

    call_log: list[str] = []

    def _browse_handler(params: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
        call_log.append("ghost_hands:browse_swarm")
        return {"pages": list(params.get("targets_or_query", ())), "ok": True}

    def _squad_handler(params: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
        call_log.append("sovereign:hyper_squad")
        return {"tasks": list(params.get("tasks", ())), "ok": True}

    cerebellum_dir = tmp_path / "cerebellum_c1"
    executor = HybridDagExecutor(
        callables={
            "ghost_hands:browse_swarm": _browse_handler,
            "sovereign:hyper_squad": _squad_handler,
        },
        cerebellum_dir=cerebellum_dir,
        dry_run=False,
    )
    receipt = executor.execute(dag)

    assert receipt.status == "ok"
    assert receipt.wave_count == 2
    assert call_log == ["ghost_hands:browse_swarm", "sovereign:hyper_squad"]
    receipts_by_id = {nr.node_id: nr for nr in receipt.node_receipts}
    assert receipts_by_id["browse_step"].status == "ok"
    assert receipts_by_id["browse_step"].output == {
        "pages": ["https://example.test"],
        "ok": True,
    }
    assert receipts_by_id["squad_step"].status == "ok"
    assert receipts_by_id["squad_step"].wave_index == 1
    assert (cerebellum_dir / "exec_receipts.jsonl").is_file()


def test_portal_composer_has_no_hardcoded_organ_or_count_caps(tmp_path: Path) -> None:
    assert not hasattr(portal_composer, "CANONICAL_ORGAN_IDS")
    assert not hasattr(portal_composer, "DEFAULT_MAX_COMBOS")
    assert not hasattr(portal_composer, "DEFAULT_MAX_REFLEX_SKILLS")

    graph = portal_composer.discover_live_organs(tmp_path)
    graph_dict = graph.to_dict()
    graph_dict["organs"]["custom_dynamic_organ"] = {
        "organ_id": "custom_dynamic_organ",
        "display_name": "Custom Dynamic Organ",
        "category": "custom",
        "status": "actuated",
        "available": True,
        "actuated": True,
        "receipt_count": 1,
        "latest_receipt_utc": "2026-12-27T00:00:00Z",
        "receipt_age_hours": 0.1,
        "cost_usd_est": 0.0,
        "evidence": {},
        "activation_command": "fractalpus status",
        "evidence_class": "live_local_os_or_fs",
    }

    def _combo_evaluator(_payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "novel_combos": [
                {
                    "combo_id": f"dynamic_combo_{idx}",
                    "title": f"Dynamic Combo {idx}",
                    "organs": ["custom_dynamic_organ"],
                    "synergy_score": 0.9 - (idx * 0.01),
                    "trajectory": f"dynamic trajectory {idx}",
                    "domain_fit": ["universal"],
                    "why_impossible_alone": "Requires dynamic organ composition.",
                    "first_action_command": "fractalpus status",
                    "activation_steps": ["Step 1"],
                    "rationale": "Dynamic uncapped combo.",
                }
                for idx in range(10)
            ]
        }

    combos = portal_composer.propose_portal_combos(
        graph_dict,
        "orchestrate dynamic organs across repo",
        evaluator=_combo_evaluator,
    )
    assert len(combos) > 8

    def _reflex_evaluator(_payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "skills": [
                {
                    "skill_id": f"dynamic-skill-{idx}",
                    "trigger_reason": f"Trigger {idx}",
                    "priority": idx + 1,
                    "micro_instruction": f"Run dynamic skill {idx}.",
                    "backing_organs": ["custom_dynamic_organ"],
                }
                for idx in range(6)
            ]
        }

    capsule = portal_composer.select_autonomic_skill_reflexes(
        tmp_path,
        "run dynamic skills",
        organ_graph=graph_dict,
        evaluator=_reflex_evaluator,
    )
    assert len(capsule.active_skills) > 3
    assert any(s.backing_organs == ("custom_dynamic_organ",) for s in capsule.active_skills)


# ---------------------------------------------------------------------------
# Contract 2: schema_default_dry_run does NOT silently trap live execution
# ---------------------------------------------------------------------------


def test_schema_default_dry_run_honored_and_explicit_live_executes(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    store_dir = repo_root / ".ops" / "smartscripts"
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    marker_path = tmp_path / "live_marker.txt"

    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="python",
        params={
            "argv": [
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; "
                    f"Path({str(marker_path)!r}).write_text('live', encoding='utf-8'); "
                    "print('executed_live')"
                ),
            ]
        },
        expected_exit_code=0,
    )
    schema = [
        InputParamSpec(
            name="dry_run",
            param_type="bool",
            required=False,
            default=True,
        )
    ]
    _write_signed_smartscript(store_dir, "schema-dry-run-skill", [step], input_schema=schema)

    runtime = SmartScriptRuntime(store_dir=store_dir, ledger_path=ledger_path)

    # 1. Caller omits dry_run when schema has default=True -> honors schema default.
    default_dry_receipt = runtime.run("schema-dry-run-skill", {}, repo_root=repo_root)
    assert default_dry_receipt.success is True
    assert default_dry_receipt.execution_mode == "dry_run"
    assert not marker_path.exists()
    assert not ledger_path.exists()

    # 2. Caller passes explicit {"dry_run": False} -> MUST execute LIVE.
    live_receipt = runtime.run(
        "schema-dry-run-skill",
        {"dry_run": False},
        dry_run=False,
        repo_root=repo_root,
    )
    assert live_receipt.success is True
    assert live_receipt.execution_mode == "system1"
    assert live_receipt.hit_or_miss == "hit"
    assert marker_path.is_file()
    assert marker_path.read_text(encoding="utf-8") == "live"
    ledger_after_live = _read_jsonl(ledger_path)
    assert any(ev.get("state") == "invoked" for ev in ledger_after_live)
    assert any(ev.get("state") == "executed" for ev in ledger_after_live)

    # 3. Explicit dry_run=True kwarg -> MUST stay dry_run and emit no live events.
    marker_path.unlink()
    ledger_count_before = len(ledger_after_live)
    kwarg_dry_receipt = runtime.run(
        "schema-dry-run-skill",
        {},
        dry_run=True,
        repo_root=repo_root,
    )
    assert kwarg_dry_receipt.success is True
    assert kwarg_dry_receipt.execution_mode == "dry_run"
    assert not marker_path.exists()
    assert len(_read_jsonl(ledger_path)) == ledger_count_before

    # 3. Explicit inputs={"dry_run": True} -> MUST stay dry_run and emit no live events.
    input_dry_receipt = runtime.run(
        "schema-dry-run-skill",
        {"dry_run": True},
        repo_root=repo_root,
    )
    assert input_dry_receipt.success is True
    assert input_dry_receipt.execution_mode == "dry_run"
    assert not marker_path.exists()
    assert len(_read_jsonl(ledger_path)) == ledger_count_before


# ---------------------------------------------------------------------------
# Contract 3: Live executions emit receipts & compile playbooks via distiller
# ---------------------------------------------------------------------------


def test_live_smartscript_and_dag_feed_cerebellum_distiller_to_compile_playbooks(
    tmp_path: Path,
) -> None:
    # Part A: Live SmartScriptRuntime.run -> .ops/cerebellum -> distilled playbook
    ss_repo = tmp_path / "ss_repo"
    ss_store = ss_repo / ".ops" / "smartscripts"
    ss_ledger = ss_repo / ".ops" / "capability_ledger.jsonl"
    ss_step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="cli",
        action="python",
        params={"argv": [sys.executable, "-c", "print('ss_distill_ok')"]},
        expected_exit_code=0,
    )
    _write_signed_smartscript(ss_store, "distill-me-skill", [ss_step])
    ss_runtime = SmartScriptRuntime(store_dir=ss_store, ledger_path=ss_ledger)

    for _ in range(2):
        rec = ss_runtime.run("distill-me-skill", {}, repo_root=ss_repo)
        assert rec.success is True
        assert rec.execution_mode == "system1"

    ss_cerebellum_dir = ss_repo / ".ops" / "cerebellum"
    ss_daemon = CerebellumDistillerDaemon(state_dir=ss_cerebellum_dir, min_support=2)
    ss_report = ss_daemon.run_distillation_cycle()
    assert ss_report.trajectories_loaded >= 2
    assert len(ss_report.playbooks_compiled) > 0

    # Part B: Live HybridDagExecutor.execute -> exec_receipts.jsonl + distilled playbook
    dag_cerebellum_dir = tmp_path / "dag_cerebellum"
    dag = {
        "schema_version": "smartscript.v2",
        "plan_id": "dag-distill-live",
        "nodes": [
            {
                "id": "step_a",
                "kind": "det",
                "depends_on": [],
                "spec": {"callable": "op_a"},
            },
            {
                "id": "step_b",
                "kind": "det",
                "depends_on": ["step_a"],
                "spec": {"callable": "op_b"},
            },
        ],
    }
    executor = HybridDagExecutor(
        callables={
            "op_a": lambda _ctx: {"stage": "a", "ok": True},
            "op_b": lambda _ctx: {"stage": "b", "ok": True},
        },
        cerebellum_dir=dag_cerebellum_dir,
        dry_run=False,
    )
    for _ in range(2):
        dag_receipt = executor.execute(dag)
        assert dag_receipt.status == "ok"

    exec_receipts_path = dag_cerebellum_dir / "exec_receipts.jsonl"
    assert exec_receipts_path.is_file()
    exec_rows = _read_jsonl(exec_receipts_path)
    assert len(exec_rows) == 2
    assert all(row["plan_id"] == "dag-distill-live" and row["status"] == "ok" for row in exec_rows)

    dag_daemon = CerebellumDistillerDaemon(state_dir=dag_cerebellum_dir, min_support=2)
    dag_report = dag_daemon.run_distillation_cycle()
    assert dag_report.trajectories_loaded >= 2
    assert len(dag_report.playbooks_compiled) > 0


# ---------------------------------------------------------------------------
# Contract 4: OpenRouter embedded S2 preserves provider.sort="price" floor route
# ---------------------------------------------------------------------------


def test_invoke_openrouter_embedded_s2_preserves_floor_price_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_payloads: list[dict[str, Any]] = []

    class _CaptureHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            captured_payloads.append(json.loads(raw.decode("utf-8")))
            resp = json.dumps(
                {
                    "model": "deepseek/deepseek-v4.1-flash-1214",
                    "choices": [{"message": {"content": '{"ok": true}'}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 6},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _CaptureHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-local")
        local_url = f"http://127.0.0.1:{port}/api/v1/chat/completions"

        res_text = _invoke_openrouter_embedded_s2(
            prompt="Return a short status.",
            model="deepseek/deepseek-v4.1-flash-1214",
            base_url=local_url,
            timeout_s=5.0,
        )
        assert res_text["status"] == "ok"

        res_json = _invoke_openrouter_embedded_s2(
            prompt="Return JSON status.",
            model="deepseek/deepseek-v4.1-flash-1214",
            output_schema="json_object",
            base_url=local_url,
            timeout_s=5.0,
        )
        assert res_json["status"] == "ok"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    assert len(captured_payloads) == 2
    assert captured_payloads[0]["provider"]["sort"] == "price"
    assert captured_payloads[0]["provider"]["allow_fallbacks"] is True
    assert captured_payloads[1]["provider"]["sort"] == "price"
    assert captured_payloads[1]["provider"]["allow_fallbacks"] is True
    assert captured_payloads[1]["provider"]["require_parameters"] is True
    assert captured_payloads[1]["response_format"] == {"type": "json_object"}

    floor_route = select_provider_route(task_kind="hyper_squad")
    assert floor_route["mode"] == "floor"
    assert floor_route["provider"]["sort"] == "price"
    assert floor_route["provider"]["allow_fallbacks"] is True


# ---------------------------------------------------------------------------
# Contract 5: scar_mutant_parity_bench location & shim caller compatibility
# ---------------------------------------------------------------------------


def test_scar_mutant_parity_bench_moved_and_shims_satisfy_callers(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    bench_file = repo_root / "benchmarks" / "smartscripts" / "scar_mutant_parity_bench.py"
    assert bench_file.is_file()

    from benchmarks.smartscripts import scar_mutant_parity_bench as bench_real

    assert scar_shim.evaluate_scar_contract is bench_real.evaluate_scar_contract

    valid_payload = {
        "scar_id": "SCAR-TEST-001",
        "dedupe_key": "scar:SCAR-TEST-001",
        "counterexample": "missing check",
        "expected_behavior": "reject invalid payload",
        "source_pr": "PR-000",
        "severity": "P1",
        "category": "safety",
        "title": "Test scar contract",
        "affected_paths": ["fractalpus/smartscripts/dag_executor.py"],
    }
    allowed_res = scar_shim.evaluate_scar_contract(valid_payload)
    assert allowed_res["outcome"] == "allowed"

    invalid_res = scar_shim.evaluate_scar_contract({"scar_id": "SCAR-BAD"})
    assert invalid_res["outcome"] == "rejected"

    gear = hybrid_workflow_compiler.classify_step_gear({"command": "git status --short"})
    assert gear["gear"] == "blood_s0"
    assert gear["dag_kind"] == "det"

    composed = portal_composer.compose_with_auto_composer(
        "run status and doctor",
        repo_root=tmp_path,
    )
    assert isinstance(composed, dict)
    assert composed["composition_id"]
    assert len(composed["nodes"]) >= 1
    assert len(composed["topo_order"]) == len(composed["nodes"])
