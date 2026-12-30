"""Behavioral tests verifying Gap #1C live wiring of 18 do_cells, jev_cells, doctrine, and octopus_reflexes organs."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, ClassVar

import pytest

from fractalpus.do_cells import (
    ghost_hands_reflex_cell,
    pin_rollback,
    stage_controller,
)
from fractalpus.do_cells.context_freshness import build_context_merkle
from fractalpus.do_cells.ephemeral_gc import EphemeralPackRegistry
from fractalpus.do_cells.injection_fence import SecurityPromotionDeniedError
from fractalpus.do_cells.stack_guard import DoCostLedger
from fractalpus.doctrine.loader import (
    capture_doctrine_candidates,
    evaluate_doctrine_subject,
    render_doctrine_registry_markdown,
    save_doctrine_registry,
)
from fractalpus.doctrine.schema import (
    DOCTRINE_SCHEMA_VERSION,
    CoverageReceiptV1,
    DoctrinePrincipleV1,
    DoctrineRegistryV1,
    DoctrineRubricV1,
    ThreeGearDivisionV1,
)
from fractalpus.jev_cells import (
    ask_pack_core,
    ask_pack_stages,
    semantic_dag,
    tuner,
    vision_assets,
)
from fractalpus.octopus_reflexes.fast_reflex import run_fast_edit_reflex


class _FakeHTTPResponse:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._data = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _make_choice_opener(model: str = "jev-1.16.0") -> Any:
    """Return a fake urllib opener that echoes deterministic 2-option choice answers."""
    calls: list[dict[str, Any]] = []

    def _opener(req: Any, timeout: float = 5.0) -> _FakeHTTPResponse:
        body = json.loads(req.data.decode("utf-8"))
        calls.append(body)
        q_map = body.get("questions", {})
        answers: dict[str, Any] = {}
        for qid, q_spec in q_map.items():
            if q_spec.get("type") == "choice":
                opts = q_spec.get("criteria") or []
                if isinstance(opts, list) and len(opts) >= 2:
                    # Prefer canonical option "alpha" regardless of slot rotation.
                    alpha_idx = 0
                    for idx, item in enumerate(opts):
                        if "alpha" in str(item).lower():
                            alpha_idx = idx
                            break
                    probs = [0.15] * len(opts)
                    probs[alpha_idx] = 0.85
                    answers[qid] = {
                        "type": "choice",
                        "choice": alpha_idx,
                        "probabilities": probs,
                    }
                elif isinstance(opts, dict) and opts:
                    keys = list(opts.keys())
                    probs_map = {k: (0.85 if k == "alpha" else 0.15) for k in keys}
                    answers[qid] = {
                        "type": "choice",
                        "choice": "alpha" if "alpha" in keys else keys[0],
                        "probabilities": probs_map,
                    }
            else:
                answers[qid] = {"type": "noul", "probability": 0.9, "answer": True}
        return _FakeHTTPResponse(
            {
                "model": model,
                "answers": answers,
                "usage": {"input_tokens": 32, "output_tokens": 8},
            }
        )

    _opener.calls = calls  # type: ignore[attr-defined]
    return _opener


def _make_sample_doctrine_registry() -> DoctrineRegistryV1:
    return DoctrineRegistryV1(
        schema_version=DOCTRINE_SCHEMA_VERSION,
        repo="josh-p-dev/Fractalpus",
        generated_utc="2026-12-29T00:00:00Z",
        coverage_receipt=CoverageReceiptV1(
            total_records=1,
            records_read=1,
            truncated_bytes=0,
            sources=["docs/DOCTRINE.json"],
            airgap_ok=True,
            s1_model="jev-1.16.0",
            s2_model="deepseek/deepseek-v4.1-flash-1214:floor",
        ),
        principles=[
            DoctrinePrincipleV1(
                doctrine_id="doc-001",
                slug="live-runtime-verification",
                title="Prefer live runtime verification",
                principle="Wire organs directly into runtime entrypoints and test real execution.",
                anti_pattern="Mock-only tautologies and import-only checks.",
                generator_reasoning="Prevents dead-code drift between modules and call sites.",
                known_flattening_modes=["mock-only tautologies", "import-only checks"],
                constituent_channel="tests/behavioral",
                three_gear_division=ThreeGearDivisionV1(
                    system_0="Verify imports and wiring receipts.",
                    system_1="Judge semantic alignment.",
                    system_2="Resolve cross-subsystem ambiguity.",
                ),
                audit_question="Are all declared organs wired into live runtime paths?",
                rubric=DoctrineRubricV1(
                    aligned="Organ is called by runtime entrypoint and tested live.",
                    violation="Organ is isolated or only referenced in mocks.",
                    escalate="Ambiguous indirect dispatch requires deeper inspection.",
                ),
                repetition_rank=1,
                repetition_count=3,
                status="active",
            )
        ],
    )


# ---------------------------------------------------------------------------
# 1. fractalpus/do_cells/ (6 wired organs across 3 hosts)
# ---------------------------------------------------------------------------


def test_stage_controller_wires_context_freshness(tmp_path: Path) -> None:
    """stage_controller.handle invokes verify_context_freshness and flags stale bundles."""
    tracked = tmp_path / "spec.md"
    tracked.write_text("v1\n", encoding="utf-8")
    bundle = build_context_merkle([tracked], repo_root=tmp_path, git_head_sha="abc123")

    fresh_res = stage_controller.handle(
        {
            "ops_dir": str(tmp_path / ".ops"),
            "repo_root": str(tmp_path),
            "git_head_sha": "abc123",
            "context_bundle": bundle,
        }
    )
    assert fresh_res["ok"] is True
    assert fresh_res["context_freshness"]["fresh"] is True

    tracked.write_text("v2-modified\n", encoding="utf-8")
    stale_res = stage_controller.handle(
        {
            "ops_dir": str(tmp_path / ".ops"),
            "repo_root": str(tmp_path),
            "git_head_sha": "abc123",
            "context_bundle": bundle,
        }
    )
    assert stale_res["ok"] is False
    assert stale_res["error"] == "CONTEXT_STALE"
    assert stale_res["context_freshness"]["fresh"] is False


def test_stage_controller_wires_ephemeral_gc(tmp_path: Path) -> None:
    """stage_controller.handle runs EphemeralPackRegistry.run_gc when run_gc=True."""
    ops_dir = tmp_path / ".ops"
    registry = EphemeralPackRegistry(ops_dir)
    old_time = datetime.now(timezone.utc) - timedelta(days=30)
    registry.register_or_parameterize(
        "old-ephemeral-intent-for-gc",
        {"id": "ephem-1"},
        similarity_fn=lambda a, b: 0.0,
        now_utc=old_time,
    )

    res = stage_controller.handle(
        {
            "ops_dir": str(ops_dir),
            "store_dir": str(ops_dir),
            "run_gc": True,
            "now_utc": datetime.now(timezone.utc),
        }
    )
    assert res["ok"] is True
    assert "ephemeral_gc" in res
    assert isinstance(res["ephemeral_gc"], dict)


def test_pin_rollback_wires_injection_fence(tmp_path: Path) -> None:
    """PinRollbackManager.pin_version and pin_rollback.handle enforce injection_fence."""
    mgr = pin_rollback.PinRollbackManager(tmp_path / "active_do.pin.json")
    mgr.pin_version("sha-good-1", source_text="def safe(x: int) -> int:\n    return x + 1\n")
    assert mgr.load_pin()["active_sha256"] == "sha-good-1"

    with pytest.raises(SecurityPromotionDeniedError):
        mgr.pin_version("sha-bad-1", source_text="eval('1 + 1')\n")

    denied = pin_rollback.handle(
        {
            "pin_manager": mgr,
            "source_text": "eval('2 + 2')\n",
        }
    )
    assert denied["ok"] is False
    assert denied["code"] == "SECURITY_PROMOTION_DENIED"
    assert denied["injection_fence"]["allowed"] is False


def test_pin_rollback_wires_stack_guard(tmp_path: Path) -> None:
    """pin_rollback.handle invokes stack_guard and records failure on budget exhaustion."""
    mgr = pin_rollback.PinRollbackManager(tmp_path / "active_do.pin.json")
    mgr.pin_version("sha-prev")
    mgr.pin_version("sha-active")

    exhausted_ledger = DoCostLedger(
        root_trace_id="trace-exhausted", max_cost_usd=0.01, max_s2_calls=1
    )
    exhausted_ledger.charge(cost_usd=0.01, s2_calls=1)

    res_fail = pin_rollback.handle(
        {
            "pin_manager": mgr,
            "cost_ledger": exhausted_ledger,
            "cost_usd": 0.05,
            "s2_calls": 1,
            "verb_id": "do.test",
            "frame_key": "do.test@abc:123",
        }
    )
    assert res_fail["ok"] is False
    assert "stack_guard" in res_fail
    assert mgr.load_pin()["consecutive_failures"] == 1

    healthy_ledger = DoCostLedger(
        root_trace_id="trace-healthy", max_cost_usd=10.0, max_s2_calls=5
    )
    res_ok = pin_rollback.handle(
        {
            "pin_manager": mgr,
            "cost_ledger": healthy_ledger,
            "route_outcome": {"status": "ok"},
            "verb_id": "do.test",
            "frame_key": "do.test@def:456",
        }
    )
    assert res_ok["pin_checked"] is True
    assert res_ok["stack_guard"]["ok"] is True


def test_ghost_hands_reflex_cell_wires_s0_precision_leaf(tmp_path: Path) -> None:
    """ghost_hands_reflex_cell.handle engages try_s0_fast_path for read-only non-GUI intents."""
    outcome: dict[str, Any] = {}
    res = ghost_hands_reflex_cell.handle(
        {
            "intent": "git status --short",
            "route_outcome": outcome,
            "ops_dir": str(tmp_path / ".ops"),
            "dry_run": True,
        }
    )
    assert "s0_fast_path" in res
    assert outcome.get("s0_fast_path") == res["s0_fast_path"]


def test_ghost_hands_reflex_cell_wires_s1_router_cell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ghost_hands_reflex_cell.handle delegates to s1_router_cell when use_s1_router=True."""
    monkeypatch.setattr(
        ghost_hands_reflex_cell,
        "try_s0_fast_path",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        ghost_hands_reflex_cell,
        "route_s1",
        lambda ctx: {"cell": "s1_router_cell", "route": "PASS_THROUGH", "stubbed": True},
    )
    outcome: dict[str, Any] = {}
    res = ghost_hands_reflex_cell.handle(
        {
            "intent": "synthesize a multi-stage data pipeline",
            "route_outcome": outcome,
            "ops_dir": str(tmp_path / ".ops"),
            "use_s1_router": True,
        }
    )
    assert res["s1_route"]["cell"] == "s1_router_cell"
    assert outcome["s1_route"]["route"] == "PASS_THROUGH"


# ---------------------------------------------------------------------------
# 2. fractalpus/jev_cells/ (6 wired organs across 4 hosts)
# ---------------------------------------------------------------------------


def test_ask_pack_stages_wires_cyclic_permutation(tmp_path: Path) -> None:
    """_run_order_verification attaches cyclic_debiased consensus for 2-option choices."""
    opener = _make_choice_opener()
    questions_copy = [
        {
            "id": "pick",
            "type": "choice",
            "instructions": "Select the best option.",
            "criteria": {"alpha": "Option A", "beta": "Option B"},
        }
    ]
    questions_map = {"pick": questions_copy[0]}
    validated = {
        "model": "jev-1.16.0",
        "answers": {
            "pick": {
                "type": "choice",
                "choice": "alpha",
                "probabilities": {"alpha": 0.85, "beta": 0.15},
            }
        },
    }
    answer_dict = dict(validated)
    vstate, _reason, _summary, detail, *_rest = ask_pack_stages._run_order_verification(
        model="jev-1.16.0",
        state_copy={"topic": "wiring"},
        questions_copy=questions_copy,
        questions_map=questions_map,
        wire_assets=None,
        body_bytes=b'{"orig":true}',
        is_vision_proactive=False,
        image_digests=(),
        url="https://example.invalid/v1/systemone",
        headers={"Content-Type": "application/json"},
        timeout_s=2.0,
        max_retries=0,
        secret="test-secret",
        opener=opener,
        validated=validated,
        answer_dict=answer_dict,
        pass1_attempts=1,
        pass1_tokens=20,
        total_attempts=1,
        total_tokens=20,
        total_output_tokens=5,
        primary_call_id="01900000-0000-7000-8000-000000000001",
        receipt_ledger_path=tmp_path / "receipts.jsonl",
        emit_receipt=False,
        conversation_id=None,
        endpoint_url="https://example.invalid/v1/systemone",
        receipt_caller_scope="test_gap1c",
        modality="text",
        state_digest="deadbeef",
        judgment_key="jk-1",
        pass2_receipt_failed=False,
    )
    assert vstate == "verified"
    assert detail is not None
    assert "cyclic_debiased" in answer_dict["permuted_choice_consensus"]["pick"]


def test_ask_pack_core_wires_semantic_dag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ask_pack invokes SemanticDependencyDAG.plan_co_batches during batch planning."""
    called_node_lists: list[list[str]] = []
    orig_plan = semantic_dag.SemanticDependencyDAG.plan_co_batches

    def _spy(self: semantic_dag.SemanticDependencyDAG, node_ids: list[str]) -> list[Any]:
        called_node_lists.append(list(node_ids))
        return orig_plan(self, node_ids)

    monkeypatch.setattr(semantic_dag.SemanticDependencyDAG, "plan_co_batches", _spy)
    monkeypatch.setenv("JEV_API_KEY", "test-key-not-real")
    opener = _make_choice_opener()

    decision = ask_pack_core.ask_pack(
        {"summary": "Check DAG wiring"},
        [{"id": "q1", "type": "noul", "instructions": "Is wiring active?"}],
        opener=opener,
        emit_receipt=False,
        enforce_budget=False,
        receipt_ledger_path=tmp_path / "receipts.jsonl",
    )
    assert decision.status == "ok"
    assert called_node_lists == [["batch_0"]]


def test_vision_assets_wires_vision_precrop() -> None:
    """plan_vision_question_batches uses vision_precrop ROI tiles when saliency_boxes exist."""
    tiles, report = vision_assets.plan_vision_roi_tiles(
        [(0.1, 0.1, 0.3, 0.3, 0.9)],
    )
    assert any(t.kind == "roi" for t in tiles)
    assert report.coverage_ratio == pytest.approx(1.0)

    questions = {
        f"q{i}": {"type": "box", "instructions": f"Locate element {i}"}
        for i in range(6)
    }
    batches_no_saliency = vision_assets.plan_vision_question_batches(
        {"caption": "ui"},
        questions,
        [{"width_px": 1024, "height_px": 768}],
        max_questions_per_batch=6,
        max_input_tokens=100_000,
    )
    batches_with_saliency = vision_assets.plan_vision_question_batches(
        {"caption": "ui", "saliency_boxes": [(0.1, 0.1, 0.4, 0.4, 0.95)]},
        questions,
        [{"width_px": 1024, "height_px": 768}],
        max_questions_per_batch=6,
        max_input_tokens=7_500,
    )
    assert len(batches_no_saliency) == 1
    assert len(batches_with_saliency) >= 2


def test_tuner_wires_outcome_collector_eval_harness_and_promotion_manager(
    tmp_path: Path,
) -> None:
    """tuner.tune_node exercises OutcomeCollector, node_eval_harness, and PromotionManager."""
    node_def = {
        "id": "gap1c_gate",
        "model": "jev-1.16.0",
        "questions": [
            {
                "id": "q_pass",
                "type": "noul",
                "instructions": "Is the candidate safe to promote?",
                "threshold": 0.72,
            }
        ],
    }
    outcomes = [
        tuner.LabeledOutcome(
            node_id="gap1c_gate", case_id="c1", predicted_prob=0.90, actual_label=True
        ),
        tuner.LabeledOutcome(
            node_id="gap1c_gate", case_id="c2", predicted_prob=0.60, actual_label=True
        ),
        tuner.LabeledOutcome(
            node_id="gap1c_gate", case_id="c3", predicted_prob=0.25, actual_label=False
        ),
        tuner.LabeledOutcome(
            node_id="gap1c_gate", case_id="c4", predicted_prob=0.10, actual_label=False
        ),
    ]
    receipt = tuner.tune_node(node_def, outcomes, state_dir=tmp_path / "jev_tuning")
    assert receipt["outcome_reconciliation"]["resolved_count"] == 4
    assert "jaggedness_lint" in receipt
    assert "blinded_eval" in receipt
    assert "promotion_gate" in receipt
    assert receipt["previous_pack_hash"]
    assert receipt["tuned_pack_hash"]
    assert Path(receipt["receipt_path"]).is_file()


# ---------------------------------------------------------------------------
# 3. fractalpus/doctrine/ (3 wired organs in loader.py)
# ---------------------------------------------------------------------------


def test_doctrine_loader_wires_renderer_capture_and_gate(tmp_path: Path) -> None:
    """loader.py exposes live wrappers for renderer, capture, and gate."""
    registry = _make_sample_doctrine_registry()
    doctrine_path = tmp_path / "docs" / "DOCTRINE.json"
    save_doctrine_registry(registry, doctrine_path)

    rendered = render_doctrine_registry_markdown(doctrine_path)
    assert "Prefer live runtime verification" in rendered
    assert DOCTRINE_SCHEMA_VERSION in rendered

    class _EmptyHarvestResult:
        prompts: ClassVar[list[Any]] = []
        records_read = 0
        total_records = 0
        truncated_bytes = 0
        coverage_receipt: ClassVar[dict[str, Any]] = {
            "total_records": 0,
            "records_read": 0,
            "truncated_bytes": 0,
            "airgap_ok": True,
        }

        def to_dict(self) -> dict[str, Any]:
            return dict(self.coverage_receipt)

    capture_receipt = capture_doctrine_candidates(
        tmp_path,
        dry_run=True,
        harvester=lambda *args, **kwargs: _EmptyHarvestResult(),
    )
    assert isinstance(capture_receipt, dict)
    assert capture_receipt.get("dry_run") is True

    gate_receipt = evaluate_doctrine_subject(
        "Plan: wire all organs directly and run behavioral tests.",
        repo_root=tmp_path,
        doctrine_path=doctrine_path,
        live=False,
    )
    assert isinstance(gate_receipt, dict)
    assert "status" in gate_receipt


# ---------------------------------------------------------------------------
# 4. fractalpus/octopus_reflexes/ (3 wired organs in fast_reflex.py)
# ---------------------------------------------------------------------------


def test_fast_reflex_wires_runner_proof_and_immune(tmp_path: Path) -> None:
    """run_fast_edit_reflex delegates to OctopusReflexRunner for proof and immune checks."""
    target = tmp_path / "sample.py"
    target.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    result = run_fast_edit_reflex(
        repo_root=tmp_path,
        changed_files=["sample.py"],
        file_contents={"sample.py": target.read_text(encoding="utf-8")},
        ledger_path=tmp_path / ".ops" / "capability_ledger.jsonl",
        execution_id="gap1c-reflex-exec",
        run_proof_check=True,
        capture_failure=True,
        failure_source="pytest_gate",
    )
    organs_seen = {
        str(ev.get("capability_id") or "")
        for ev in result.ledger_events
        if isinstance(ev, dict)
    }
    assert "oss_shield" in organs_seen
    assert "proof_verifier" in organs_seen or "conformal_gate" in organs_seen
    assert "causal_replay" in organs_seen or any(
        "immune_reflex:" in adv for adv in result.advisories
    )
    assert result.elapsed_ms >= 0.0
    assert any(
        ev.get("execution_id") == "gap1c-reflex-exec"
        for ev in result.ledger_events
        if isinstance(ev, dict)
    )
