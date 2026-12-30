"""Real behavioral test suite for Triad Meta-SmartScript Composer (#4816).

Covers:
1. Nested `sub_smartscript` 3-System Early-Exit Cascade (`S0 -> S1 -> S2`):
   - Dynamic discovery of real `*.smartscript.json` child packs via `pack_dirs`.
   - S0-resolved inputs early-exit at `$0` (`s0_used=True, s1_used=False, s2_used=False`).
   - Ambiguous S0 inputs hit S1 (`jev-1.16.0`) and early-exit on `"act"` or `"hold"`.
   - S1 `"escalate"` ALWAYS triggers S2 (`deepseek/deepseek-v4.1-flash-1214:floor`)
     with ZERO `max_tokens` cap in the S2 request.
   - `TriadCascadeReceipt.to_dict()` exposes required provenance fields.
2. Focused PR Verification + Merge goal in `compose_goal`:
   - Produces a tight, relevant DAG with ZERO unrelated creative/podcast/social packs
     (`podcast-compile`, `social-launch-kit`, `morning-ceo-briefing`).
3. `compose_goal` honors `jev_tri_state == "escalate"`:
   - When `use_s2=True` and S1 returns `"escalate"`, invokes S2 and returns
     `s2_used == True` and `s2_reason == "jev_s1_escalate"`.
4. Fail-closed Cycle, Depth, and SHA-256 Integrity Guards:
   - Cyclic `sub_smartscript` (`A -> B -> A`) raises `TriadCycleError`.
   - Excessive recursion depth raises `TriadDepthError`.
   - Tampered SHA-256 digest (or missing digest when `require_sha256=True`)
     raises `TriadIntegrityError`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
)
from fractalpus.smartscripts.auto_composer import compose_goal
from fractalpus.smartscripts.triad_composer import (
    TriadCascadeReceipt,
    TriadComposerEngine,
    TriadCycleError,
    TriadDepthError,
    TriadIntegrityError,
    compute_file_sha256,
    discover_smartscript_packs,
    execute_triad_smartscript,
    verify_pack_sha256,
)


def _write_pack(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


class _RecordingS2Client:
    """Minimal recording S2 client stub that captures request kwargs."""

    def __init__(self, response_text: str = '{"summary": "s2_resolved", "plan": []}') -> None:
        self.calls: list[dict[str, Any]] = []
        self.response_text = response_text

    def complete(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"args": args, "kwargs": dict(kwargs)})
        return {
            "model": kwargs.get("model", OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL),
            "content": self.response_text,
            "usage": {"prompt_tokens": 12, "completion_tokens": 8},
        }

    def chat(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.complete(*args, **kwargs)

    def __call__(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.complete(*args, **kwargs)


def _build_nested_triad_packs(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a parent meta-pack referencing two real child .smartscript.json packs."""
    child_parse = _write_pack(
        tmp_path / "child_parse.smartscript.json",
        {
            "schema_version": "smartscript.v2",
            "id": "child-parse-v1",
            "name": "Child Parse",
            "steps": [
                {
                    "id": "parse_step",
                    "tier": "S0",
                    "kind": "python_callable",
                    "callable": "parse_input",
                    "input_bindings": {"text": "inputs.text"},
                    "output_namespace": "parsed",
                }
            ],
        },
    )
    child_classify = _write_pack(
        tmp_path / "child_classify.smartscript.json",
        {
            "schema_version": "smartscript.v2",
            "id": "child-classify-v1",
            "name": "Child Classify",
            "steps": [
                {
                    "id": "classify_step",
                    "tier": "S0",
                    "kind": "python_callable",
                    "callable": "classify_parsed",
                    "input_bindings": {
                        "ambiguous": "inputs.ambiguous",
                        "label": "inputs.label",
                    },
                    "output_namespace": "classification",
                }
            ],
        },
    )

    parse_sha = compute_file_sha256(child_parse)
    classify_sha = compute_file_sha256(child_classify)

    parent = _write_pack(
        tmp_path / "parent_meta.smartscript.json",
        {
            "schema_version": "smartscript.v2",
            "id": "parent-meta-v1",
            "name": "Parent Meta Triad Pack",
            "triad_meta": {
                "early_exit_enabled": True,
                "s1_model": HOSTED_JEV_MODEL_ID,
                "s2_model": OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
            },
            "steps": [
                {
                    "id": "run_child_parse",
                    "tier": "S0",
                    "kind": "sub_smartscript",
                    "sub_smartscript": "child-parse-v1",
                    "expected_sha256": parse_sha,
                    "input_bindings": {"text": "inputs.text"},
                    "output_namespace": "parse_out",
                },
                {
                    "id": "run_child_classify",
                    "tier": "S0",
                    "kind": "sub_smartscript",
                    "sub_smartscript": "child-classify-v1",
                    "expected_sha256": classify_sha,
                    "input_bindings": {
                        "ambiguous": "inputs.ambiguous",
                        "label": "parse_out.label",
                    },
                    "output_namespace": "classify_out",
                },
                {
                    "id": "s1_gate",
                    "tier": "S1",
                    "kind": "jev_s1_gate",
                    "output_namespace": "s1_out",
                },
                {
                    "id": "s2_reason",
                    "tier": "S2",
                    "kind": "s2_escalate",
                    "output_namespace": "s2_out",
                },
            ],
        },
    )
    return parent, child_parse, child_classify


def _sample_callables() -> dict[str, Any]:
    return {
        "parse_input": lambda inputs: {"label": str(inputs.get("text", "")).strip().lower()},
        "classify_parsed": lambda inputs: {
            "label": inputs.get("label", ""),
            "ambiguous": bool(inputs.get("ambiguous", False)),
            "needs_s1": bool(inputs.get("ambiguous", False)),
        },
    }


# ---------------------------------------------------------------------------
# 1. Nested sub_smartscript 3-System Early-Exit Cascade
# ---------------------------------------------------------------------------


def test_discover_smartscript_packs_finds_custom_pack_dirs(tmp_path: Path) -> None:
    _write_pack(
        tmp_path / "alpha.smartscript.json",
        {"schema_version": "smartscript.v2", "id": "alpha-pack", "steps": []},
    )
    _write_pack(
        tmp_path / "nested" / "beta.smartscript.json",
        {"schema_version": "smartscript.v2", "id": "beta-pack", "steps": []},
    )
    discovered = discover_smartscript_packs([tmp_path])
    assert "alpha-pack" in discovered
    assert "beta-pack" in discovered
    assert discovered["alpha-pack"].is_file()
    assert discovered["beta-pack"].is_file()


def test_triad_cascade_s0_early_exit(tmp_path: Path) -> None:
    parent, _, _ = _build_nested_triad_packs(tmp_path)
    jev_calls = 0

    def _jev_should_not_run(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal jev_calls
        jev_calls += 1
        return {"tri_state": "act", "confidence": 0.99}

    s2_client = _RecordingS2Client()
    receipt = execute_triad_smartscript(
        parent,
        inputs={"text": "verify tests", "ambiguous": False},
        pack_dirs=[tmp_path],
        require_sha256=False,
        jev_ask_fn=_jev_should_not_run,
        s2_client=s2_client,
        python_callables=_sample_callables(),
    )

    assert isinstance(receipt, TriadCascadeReceipt)
    assert receipt.s0_used is True
    assert receipt.s1_used is False
    assert receipt.s2_used is False
    assert receipt.early_exit_tier == "S0"
    assert receipt.estimated_cost_usd == 0.0
    assert receipt.sha256_verified is True
    assert jev_calls == 0
    assert s2_client.calls == []

    data = receipt.to_dict()
    for key in (
        "s0_used",
        "s1_used",
        "s2_used",
        "s1_tri_state",
        "early_exit_tier",
        "tier_latency_ms",
        "step_traces",
        "sha256_verified",
    ):
        assert key in data, f"Missing required receipt key: {key}"


@pytest.mark.parametrize("tri_state", ["act", "hold"])
def test_triad_cascade_s1_early_exit_on_act_or_hold(
    tmp_path: Path,
    tri_state: str,
) -> None:
    parent, _, _ = _build_nested_triad_packs(tmp_path)
    jev_calls: list[dict[str, Any]] = []

    def _jev_ask(*args: Any, **kwargs: Any) -> dict[str, Any]:
        jev_calls.append({"args": args, "kwargs": kwargs})
        return {"tri_state": tri_state, "confidence": 0.88, "model": HOSTED_JEV_MODEL_ID}

    s2_client = _RecordingS2Client()
    engine = TriadComposerEngine(
        pack_dirs=[tmp_path],
        require_sha256=False,
        jev_ask_fn=_jev_ask,
        s2_client=s2_client,
        python_callables=_sample_callables(),
    )
    receipt = engine.execute(parent, inputs={"text": "ambiguous input", "ambiguous": True})

    assert receipt.s0_used is True
    assert receipt.s1_used is True
    assert receipt.s1_model == HOSTED_JEV_MODEL_ID
    assert receipt.s1_tri_state == tri_state
    assert receipt.s2_used is False
    assert receipt.early_exit_tier == "S1"
    assert len(jev_calls) == 1
    assert s2_client.calls == []


def test_triad_cascade_s1_escalate_triggers_s2_without_max_tokens_cap(
    tmp_path: Path,
) -> None:
    parent, _, _ = _build_nested_triad_packs(tmp_path)

    def _jev_escalate(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"tri_state": "escalate", "confidence": 0.42, "model": HOSTED_JEV_MODEL_ID}

    s2_client = _RecordingS2Client()
    receipt = execute_triad_smartscript(
        parent,
        inputs={"text": "complex ambiguous multi-repo change", "ambiguous": True},
        pack_dirs=[tmp_path],
        require_sha256=False,
        jev_ask_fn=_jev_escalate,
        s2_client=s2_client,
        python_callables=_sample_callables(),
    )

    assert receipt.s0_used is True
    assert receipt.s1_used is True
    assert receipt.s1_tri_state == "escalate"
    assert receipt.s2_used is True
    assert receipt.s2_model == OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL
    assert receipt.early_exit_tier == "S2"
    assert len(s2_client.calls) >= 1

    # Verify ZERO max_tokens cap in the S2 request payload/kwargs.
    call_kwargs = s2_client.calls[0]["kwargs"]
    assert call_kwargs.get("max_tokens") is None


# ---------------------------------------------------------------------------
# 2. Focused PR Verification + Merge goal in compose_goal
# ---------------------------------------------------------------------------


def test_compose_goal_focused_pr_verify_and_merge_avoids_unrelated_packs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    result = compose_goal(
        "verify PR #42 tests, run lint, and merge pull request",
        dry_run=True,
        use_jev=False,
        use_s2=False,
    )
    assert result["ok"] is True
    assert result["plan"] is not None
    node_ids = {node["pack_id"] for node in result["plan"].get("nodes", [])}
    forbidden = {"podcast-compile", "social-launch-kit", "morning-ceo-briefing"}
    assert node_ids.isdisjoint(forbidden), (
        f"Unrelated packs leaked into PR verify/merge plan: {sorted(node_ids & forbidden)}"
    )


# ---------------------------------------------------------------------------
# 3. compose_goal honors jev_tri_state == "escalate"
# ---------------------------------------------------------------------------


def test_compose_goal_honors_jev_escalate_and_invokes_s2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.smartscripts.auto_composer as auto_composer_mod

    monkeypatch.setenv("TYPESAFE_API_KEY", "test-jev-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    def _fake_maybe_jev(_goal: str, plans: list[Any], *, use_jev: bool) -> tuple[list[Any], dict[str, Any]]:
        assert use_jev is True
        return plans, {
            "jev_used": True,
            "jev_model": HOSTED_JEV_MODEL_ID,
            "jev_tri_state": "escalate",
        }

    monkeypatch.setattr(auto_composer_mod, "_maybe_run_jev_s1", _fake_maybe_jev)

    s2_client = _RecordingS2Client(
        response_text=json.dumps({"selected_pack_ids": [], "rationale": "surgical s2 plan"})
    )
    result = compose_goal(
        "verify PR #42 tests, run lint, and merge pull request",
        dry_run=True,
        use_jev=True,
        use_s2=True,
        s2_client=s2_client,
    )

    provenance = result.get("provenance", {})
    assert provenance.get("s2_used") is True
    assert provenance.get("s2_reason") == "jev_s1_escalate"
    assert provenance.get("s2_reason") != "s0_sufficient"


# ---------------------------------------------------------------------------
# 4. Fail-closed Cycle, Depth & SHA-256 Integrity Guards
# ---------------------------------------------------------------------------


def test_triad_cycle_guard_raises_triad_cycle_error(tmp_path: Path) -> None:
    pack_a = _write_pack(
        tmp_path / "cycle_a.smartscript.json",
        {
            "schema_version": "smartscript.v2",
            "id": "cycle-a",
            "steps": [
                {
                    "id": "to_b",
                    "tier": "S0",
                    "kind": "sub_smartscript",
                    "sub_smartscript": "cycle-b",
                }
            ],
        },
    )
    _write_pack(
        tmp_path / "cycle_b.smartscript.json",
        {
            "schema_version": "smartscript.v2",
            "id": "cycle-b",
            "steps": [
                {
                    "id": "to_a",
                    "tier": "S0",
                    "kind": "sub_smartscript",
                    "sub_smartscript": "cycle-a",
                }
            ],
        },
    )

    engine = TriadComposerEngine(pack_dirs=[tmp_path])
    with pytest.raises(TriadCycleError):
        engine.execute(pack_a)


def test_triad_depth_guard_raises_triad_depth_error(tmp_path: Path) -> None:
    for idx in range(5):
        next_step = (
            [
                {
                    "id": f"call_{idx + 1}",
                    "tier": "S0",
                    "kind": "sub_smartscript",
                    "sub_smartscript": f"depth-{idx + 1}",
                }
            ]
            if idx < 4
            else []
        )
        _write_pack(
            tmp_path / f"depth_{idx}.smartscript.json",
            {
                "schema_version": "smartscript.v2",
                "id": f"depth-{idx}",
                "steps": next_step,
            },
        )

    engine = TriadComposerEngine(pack_dirs=[tmp_path], max_depth=2)
    with pytest.raises(TriadDepthError):
        engine.execute("depth-0")


def test_triad_sha256_integrity_guard_fails_closed(tmp_path: Path) -> None:
    child = _write_pack(
        tmp_path / "child.smartscript.json",
        {"schema_version": "smartscript.v2", "id": "integrity-child", "steps": []},
    )
    # Missing digest when require_sha256=True -> fail closed.
    with pytest.raises(TriadIntegrityError):
        verify_pack_sha256(child, None, require_sha256=True)

    # Tampered digest -> fail closed.
    with pytest.raises(TriadIntegrityError):
        verify_pack_sha256(child, "0" * 64, require_sha256=True)

    # End-to-end engine check with tampered expected_sha256.
    parent = _write_pack(
        tmp_path / "parent.smartscript.json",
        {
            "schema_version": "smartscript.v2",
            "id": "integrity-parent",
            "steps": [
                {
                    "id": "call_child",
                    "tier": "S0",
                    "kind": "sub_smartscript",
                    "sub_smartscript": "integrity-child",
                    "expected_sha256": "deadbeef" * 8,
                }
            ],
        },
    )
    engine = TriadComposerEngine(pack_dirs=[tmp_path], require_sha256=True)
    with pytest.raises(TriadIntegrityError):
        engine.execute(parent)
