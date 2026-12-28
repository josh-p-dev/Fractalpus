"""Tests for Rev 65 SmartScripts embedded_s2 Hybrid DAG Nodes & Semantic JIT Parameterization."""

from __future__ import annotations

import http.server
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import BudgetLedger
from fractalpus.smartscripts.adhoc_interceptor import (
    clear_health_cache,
    suggest_smartscript_for_command,
)
from fractalpus.smartscripts.autonomic_jit_distiller import (
    propose_hybrid_parameterization,
)
from fractalpus.smartscripts.dag import (
    ACTIVE_NODE_KINDS,
    DEFAULT_EMBEDDED_S2_MODEL,
    DagNode,
    DagPlan,
    DagValidationError,
    compile_dag,
    resolve_embedded_s2_default_model,
)
from fractalpus.smartscripts.dag_executor import (
    HybridDagExecutor,
    estimate_embedded_s2_cost_usd,
)


def test_embedded_s2_dag_compile_roundtrip_and_alias_normalization() -> None:
    assert "embedded_s2" in ACTIVE_NODE_KINDS

    alias_node = DagNode(
        id="n_alias",
        kind="llm_s2",
        spec={
            "prompt_template": "Summarize {diff}",
            "output_schema": {"summary": "str", "risk": "str"},
            "verify_with_jev_s1": True,
            "fallback_kind": "hold",
        },
    )
    assert alias_node.kind == "embedded_s2"
    assert alias_node.spec["model"] == resolve_embedded_s2_default_model()

    plan = compile_dag(
        "yin-yang-roundtrip",
        [
            DagNode(id="det_collect", kind="det", spec={"callable": "collect"}),
            DagNode(
                id="s2_analyze",
                kind="embedded_s2",
                depends_on=("det_collect",),
                spec={
                    "prompt_template": "Analyze {det_collect}",
                    "input_bindings": {"det_collect": "det_collect"},
                    "output_schema": {"summary": "str"},
                },
            ),
        ],
    )
    d1 = plan.to_dict()
    plan2 = DagPlan.from_dict(d1)
    assert plan2.to_dict() == d1
    assert plan2.canonical_hash() == plan.canonical_hash()


def test_embedded_s2_validation_and_g9_timer_ban() -> None:
    with pytest.raises(DagValidationError, match="prompt_template"):
        DagNode(id="missing_prompt", kind="embedded_s2", spec={})

    with pytest.raises(DagValidationError, match="G9 violation"):
        DagNode(
            id="bad_cron",
            kind="embedded_s2",
            spec={"prompt": "Summarize", "trigger": "cron"},
        )

    with pytest.raises(DagValidationError, match="G9 violation"):
        DagNode(
            id="bad_interval",
            kind="embedded_s2",
            spec={"prompt": "Summarize", "interval_s": 60},
        )

    with pytest.raises(DagValidationError, match="fallback_kind"):
        DagNode(
            id="bad_fb",
            kind="embedded_s2",
            spec={"prompt": "Summarize", "fallback_kind": "invalid_kind"},
        )


def test_hybrid_yin_yang_dag_det_embedded_s2_jev_s1_det_gate() -> None:
    plan = compile_dag(
        "yin-yang-e2e",
        [
            DagNode(id="det_gather", kind="det", spec={"callable": "gather"}),
            DagNode(
                id="s2_triage",
                kind="embedded_s2",
                depends_on=("det_gather",),
                spec={
                    "prompt_template": "Triage: {gathered}",
                    "input_bindings": {"gathered": "det_gather"},
                    "output_schema": {"summary": "str", "verdict": "str"},
                    "verify_with_jev_s1": True,
                },
            ),
            DagNode(
                id="det_gate",
                kind="det",
                depends_on=("s2_triage",),
                spec={"callable": "final_gate"},
            ),
        ],
    )

    def fake_embedded_s2(**kwargs: Any) -> dict[str, Any]:
        assert "3 failing tests" in kwargs["prompt"]
        return {
            "status": "ok",
            "content": json.dumps({"summary": "Flaky timeout in worker", "verdict": "proceed"}),
            "model": DEFAULT_EMBEDDED_S2_MODEL,
            "input_tokens": 500,
            "output_tokens": 100,
            "cache_hit": False,
        }

    def fake_ask_pack(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "answer": {"claims_match_receipts": True, "confidence": 0.95},
            "answered_model": "jev-1.16.0",
            "input_tokens": 120,
            "output_tokens": 0,
        }

    executor = HybridDagExecutor(
        callables={
            "gather": lambda: {"failures": "3 failing tests"},
            "final_gate": lambda: {"gated": True},
        },
        embedded_s2_fn=fake_embedded_s2,
        ask_pack_fn=fake_ask_pack,
    )
    receipt = executor.execute(plan)
    assert receipt.status == "ok"
    assert receipt.wave_count == 3

    s2_rec = next(r for r in receipt.node_receipts if r.node_id == "s2_triage")
    assert s2_rec.execution_tier == "tier_2_5_embedded_s2"
    assert s2_rec.status == "ok"
    assert s2_rec.input_tokens == 500
    assert s2_rec.output_tokens == 100
    assert s2_rec.tokens_used == 600
    assert s2_rec.estimated_cost_usd == estimate_embedded_s2_cost_usd(500, 100)
    assert s2_rec.model_id == DEFAULT_EMBEDDED_S2_MODEL
    assert s2_rec.output["content"]["summary"] == "Flaky timeout in worker"
    assert "jev_s1_verification" in s2_rec.output


def test_embedded_s2_schema_validation_failure_budget_block_and_fallback(tmp_path: Path) -> None:
    # 1. S0 output_schema missing required keys -> error
    schema_plan = compile_dag(
        "schema-fail",
        [
            DagNode(
                id="s2_bad",
                kind="embedded_s2",
                spec={
                    "prompt": "Return JSON",
                    "output_schema": {"summary": "str", "required_field": "str"},
                },
            )
        ],
    )
    exec_schema = HybridDagExecutor(
        embedded_s2_fn=lambda **_kw: {
            "status": "ok",
            "content": json.dumps({"summary": "only summary"}),
            "input_tokens": 50,
            "output_tokens": 20,
        }
    )
    schema_receipt = exec_schema.execute(schema_plan)
    assert schema_receipt.status == "error"
    assert "missing required keys" in (schema_receipt.node_receipts[0].error or "")

    # 2. BudgetLedger cap exceeded -> fail-closed blocked
    ledger = BudgetLedger(tmp_path / "budget.db", default_cap_usd=0.0000001)
    budget_plan = compile_dag(
        "budget-block",
        [
            DagNode(
                id="s2_over_cap",
                kind="embedded_s2",
                spec={"prompt": "X" * 400, "max_tokens": 1000},
            )
        ],
    )
    exec_budget = HybridDagExecutor(
        budget_ledger=ledger,
        budget_scope="tiny_scope",
        embedded_s2_fn=lambda **_kw: {"status": "ok", "content": "should not run"},
    )
    budget_receipt = exec_budget.execute(budget_plan)
    assert budget_receipt.status == "blocked"
    assert "InsufficientBudgetError" in (budget_receipt.node_receipts[0].error or "")

    # 3. Unconfigured fail_open fallback
    fb_plan = compile_dag(
        "fallback-det",
        [
            DagNode(
                id="s2_fb",
                kind="embedded_s2",
                spec={
                    "prompt": "Summarize",
                    "fallback_kind": "det",
                    "fallback_callable": "det_backup",
                },
            )
        ],
    )
    exec_fb = HybridDagExecutor(
        callables={"det_backup": lambda: {"backup": True}},
        embedded_s2_fn=lambda **_kw: {"status": "unconfigured", "reason": "OPENROUTER_API_KEY missing"},
    )
    fb_receipt = exec_fb.execute(fb_plan)
    fb_node = fb_receipt.node_receipts[0]
    assert fb_node.status == "fallback"
    assert fb_node.output["fallback_kind"] == "det"
    assert fb_node.output["value"] == {"backup": True}


def test_embedded_s2_real_loopback_http_openrouter_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_requests: list[dict[str, Any]] = []

    class _OpenRouterHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            captured_requests.append(body)
            resp = {
                "id": "gen-loopback-1",
                "model": body.get("model", DEFAULT_EMBEDDED_S2_MODEL),
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"status": "green", "note": "loopback ok"}),
                        }
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30},
            }
            encoded = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _OpenRouterHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-loopback-key")
        plan = compile_dag(
            "loopback-openrouter",
            [
                DagNode(
                    id="s2_http",
                    kind="embedded_s2",
                    spec={
                        "prompt": "Check secret sk-1234567890abcdef and report",
                        "output_schema": {"status": "str", "note": "str"},
                    },
                )
            ],
        )
        executor = HybridDagExecutor(
            openrouter_base_url=f"http://127.0.0.1:{port}/api/v1/chat/completions",
        )
        receipt = executor.execute(plan)
        assert receipt.status == "ok"
        node_rec = receipt.node_receipts[0]
        assert node_rec.execution_tier == "tier_2_5_embedded_s2"
        assert node_rec.input_tokens == 120
        assert node_rec.output_tokens == 30
        assert node_rec.output["content"] == {"status": "green", "note": "loopback ok"}
        assert len(captured_requests) == 1
        sent_msg = captured_requests[0]["messages"][-1]["content"]
        assert "sk-1234567890abcdef" not in sent_msg
        assert "REDACTED" in sent_msg
    finally:
        server.shutdown()
        server.server_close()


def test_autonomic_jit_semantic_parameterization_and_s0_injection_rejection(tmp_path: Path) -> None:
    trajs = [
        ["pytest", "-q", "tests/test_alpha.py"],
        ["pytest", "-q", "tests/test_beta.py"],
    ]

    # 1. Valid LLM parameterization proposal passes S0 safety
    res_ok = propose_hybrid_parameterization(
        trajs,
        repo_root=tmp_path,
        embedded_s2_fn=lambda **_kw: {
            "status": "ok",
            "content": json.dumps(
                {
                    "command_template": ["pytest", "-q", "{target}"],
                    "parameters": ["target"],
                    "include_embedded_s2_summary": True,
                    "summary_prompt": "Summarize failing pytest assertions",
                }
            ),
        },
    )
    assert res_ok["status"] == "proposed"
    assert res_ok["command_template"] == ["pytest", "-q", "{target}"]
    assert res_ok["parameters"] == ["target"]
    assert res_ok["include_embedded_s2_summary"] is True

    # 2. Unsafe LLM-proposed shell injection template is REJECTED by S0!
    res_bad = propose_hybrid_parameterization(
        trajs,
        repo_root=tmp_path,
        embedded_s2_fn=lambda **_kw: {
            "status": "ok",
            "content": json.dumps(
                {
                    "command_template": ["pytest", "-q", "{target}", ";", "rm", "-rf", "/"],
                    "parameters": ["target"],
                    "include_embedded_s2_summary": False,
                }
            ),
        },
    )
    assert res_bad["status"] == "rejected"
    assert res_bad["reason"].startswith("s0_safety_rejected:")


def test_adhoc_interceptor_suggest_smartscript_exact_and_semantic(tmp_path: Path) -> None:
    clear_health_cache()
    ops_dir = tmp_path / ".ops"
    sm_dir = ops_dir / "smartscripts"
    skill_dir = sm_dir / "py-test"
    skill_dir.mkdir(parents=True)
    (sm_dir / "capability_index.json").write_text(
        json.dumps(
            {
                "skills": [
                    {
                        "skill_id": "py-test",
                        "active_version": 1,
                        "health_state": "healthy",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (skill_dir / "active.json").write_text(json.dumps({"active_version": 1}), encoding="utf-8")
    (skill_dir / "v1.manifest.json").write_text(
        json.dumps({"enabled": True, "degraded": False, "health_state": "healthy"}),
        encoding="utf-8",
    )

    sem_res = suggest_smartscript_for_command(
        "run all unit tests for smartscripts module",
        ws_root=tmp_path,
        ops_dir=ops_dir,
        semantic_matcher=lambda _cmd, healthy: (
            {"skill_id": "py-test", "confidence": 0.91} if "py-test" in healthy else None
        ),
    )
    assert sem_res["matched"] is True
    assert sem_res["match_tier"] == "s2_semantic"
    assert sem_res["target_id"] == "py-test"
