"""Behavioral isolation and determinism contracts for `runtime` and `subplaybook`."""

from __future__ import annotations

import json
from typing import Any

import pytest

from fractalpus.smartscripts import runtime as runtime_mod
from fractalpus.smartscripts import subplaybook as subplaybook_mod


def _make_runtime(tmp_path: Any, **kwargs: Any) -> runtime_mod.SmartScriptRuntime:
    store_dir = tmp_path / "smartscripts"
    return runtime_mod.SmartScriptRuntime(
        store_dir=store_dir,
        receipt_log_path=store_dir / "exec_receipts.jsonl",
        ledger_path=tmp_path / "capability_ledger.jsonl",
        prefer_native=False,
        **kwargs,
    )


def test_runtime_callable_registry_is_isolated_from_caller_dict(tmp_path: Any) -> None:
    caller_callables: dict[str, Any] = {"custom_op": lambda **kw: {"ok": True, "kw": kw}}
    rt = _make_runtime(tmp_path, callable_registry=caller_callables)

    caller_callables["custom_op"] = lambda **kw: {"ok": False}
    caller_callables["injected_after_init"] = lambda **kw: {"bad": True}

    assert "injected_after_init" not in rt.callable_registry
    assert rt.callable_registry["custom_op"](x=7) == {"ok": True, "kw": {"x": 7}}


def test_runtime_pack_seal_verify_and_replay_envelope_are_deterministic(tmp_path: Any) -> None:
    rt = _make_runtime(tmp_path)
    manifest = {
        "schema": "smartscript.v2",
        "skill_id": "demo-pack",
        "version": 1,
        "steps": [{"id": "s1", "kind": "noop"}],
    }

    sealed_a = rt.seal_pack(manifest)
    sealed_b = rt.seal_pack(manifest)
    assert sealed_a["sha256"] == sealed_b["sha256"]

    verified = rt.verify_pack(manifest, expected_sha256=sealed_a["sha256"])
    assert verified["ok"] is True

    tampered = rt.verify_pack({**manifest, "version": 2}, expected_sha256=sealed_a["sha256"])
    assert tampered["ok"] is False

    env_a = rt.dispatch_replay_envelope(
        manifest,
        expected_sha256=sealed_a["sha256"],
        replay_nonce="nonce-1",
    )
    env_b = rt.dispatch_replay_envelope(
        manifest,
        expected_sha256=sealed_a["sha256"],
        replay_nonce="nonce-1",
    )
    assert env_a == env_b


def test_runtime_missing_skill_emits_fail_closed_receipt(tmp_path: Any) -> None:
    rt = _make_runtime(tmp_path)
    receipt = rt.run("nonexistent-skill-vh2", {}, require_live_provenance=False)

    assert receipt.success is False
    assert receipt.fallback_reason
    assert rt.receipt_log_path.exists()
    rows = [
        json.loads(line)
        for line in rt.receipt_log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) >= 1
    assert rows[-1]["skill_id"] == "nonexistent-skill-vh2"
    assert rows[-1]["success"] is False


def test_runtime_render_step_params_resolves_inputs_and_defers_unresolved(tmp_path: Any) -> None:
    rt = _make_runtime(tmp_path)
    params = {"greeting": "hello {{name}}", "prev": "{{steps.0.outputs.value}}"}

    resolved = rt.render_step_params(
        params,
        inputs={"name": "world"},
        step_outputs=[{"outputs": {"value": "42"}}],
    )
    assert resolved == {"greeting": "hello world", "prev": "42"}

    deferred = rt.render_step_params(
        {"greeting": "hello {{name}}", "future": "{{steps.3.outputs.value}}"},
        inputs={"name": "world"},
        step_outputs=[],
        defer_unresolved_steps=True,
    )
    assert deferred["greeting"] == "hello world"
    assert "{{steps.3.outputs.value}}" in deferred["future"]


def test_subplaybook_parse_immutable_ref_enforces_pinning() -> None:
    digest = "a" * 64
    playbook_id, parsed_digest = subplaybook_mod.parse_immutable_ref(f"build-core@sha256:{digest}")
    assert playbook_id == "build-core"
    assert parsed_digest == digest

    with pytest.raises((subplaybook_mod.SubPlaybookContractError, subplaybook_mod.SubPlaybookError, ValueError)):
        subplaybook_mod.parse_immutable_ref("build-core")

    with pytest.raises((subplaybook_mod.SubPlaybookContractError, subplaybook_mod.SubPlaybookError, ValueError)):
        subplaybook_mod.parse_immutable_ref("build-core@sha256:not-a-full-digest")


def test_subplaybook_cycle_detection_and_acyclic_depth() -> None:
    acyclic = {"a": ["b", "c"], "b": ["d"], "c": ["d"], "d": []}
    assert subplaybook_mod.detect_call_graph_cycles(acyclic) == []
    assert subplaybook_mod.compute_acyclic_depth("a", acyclic) >= 2

    cyclic = {"a": ["b"], "b": ["a"]}
    cycles = subplaybook_mod.detect_call_graph_cycles(cyclic)
    assert cycles

    with pytest.raises((subplaybook_mod.SubPlaybookCycleError, subplaybook_mod.SubPlaybookError, ValueError)):
        subplaybook_mod.compute_acyclic_depth("a", cyclic)


def test_subplaybook_parameter_binding_and_output_namespace_isolation() -> None:
    parent_context = {"target": "pkg", "nested": {"k": "v"}, "secret": "do-not-leak"}
    bound = subplaybook_mod.bind_parameters({"target": "{{target}}", "nested": "{{nested}}"}, parent_context)
    assert bound["target"] == "pkg"
    assert "secret" not in bound

    bound["target"] = "mutated"
    assert parent_context["target"] == "pkg"

    receipt = subplaybook_mod.SubPlaybookReceipt(
        playbook_id="child-pb",
        version=1,
        sha256="b" * 64,
        status="ok",
        cache_hit=False,
        cache_key="k1",
        call_chain=("parent", "child-pb"),
        depth=1,
        bound_inputs={"target": "pkg"},
        outputs={"status": "ok"},
        latency_ms=1.0,
        tokens_used=0,
        estimated_cost_usd=0.0,
    )
    ns_out = subplaybook_mod.apply_output_namespace(receipt, "child")
    assert ns_out == {"child": {"status": "ok"}}
    assert "status" not in ns_out
    ns_out["child"]["status"] = "mutated"
    assert receipt.outputs["status"] == "ok"


def test_subplaybook_main_help_exits_cleanly(capsys: pytest.CaptureFixture[str]) -> None:
    rc = subplaybook_mod.main([])
    assert rc == 0
    captured = capsys.readouterr()
    assert "DAG Executor" in captured.out
