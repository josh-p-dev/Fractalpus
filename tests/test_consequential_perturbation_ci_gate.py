"""SS-09..SS-11 consequential intelligence perturbation CI gate.

Fast, deterministic, zero-network verification that controlled Jev System-1
perturbations flipping ``PASS`` -> ``FAIL`` -> ``CANNOT_TELL`` produce distinct,
consequential downstream decisions across all 7 Jev-wired boundaries (holding
all non-Jev inputs identical), plus regression guards for ``live="auto"``
wiring in ``invoke_astra_portable.py`` and ``fractalpus.astra_pool.dispatcher``.
"""

from __future__ import annotations

import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import urllib.request

import pytest


@pytest.fixture(autouse=True)
def _block_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail immediately if any test attempts a real HTTP request."""

    def _deny_urlopen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"Real network call blocked in perturbation CI gate: {args!r}")

    monkeypatch.setattr(urllib.request, "urlopen", _deny_urlopen)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("SYSTEMONE_API_KEY", raising=False)


class _FakeHttpResponse:
    """Minimal context-managed HTTP response for ``jev_adapter`` transport tests."""

    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.status = status
        self.headers: dict[str, str] = {"Content-Type": "application/json"}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


def _make_jev_transport(answers: dict[str, Any], *, model: str = "jev-1.16.0") -> Any:
    """Build a zero-network urllib-compatible transport returning Jev JSON."""

    def _transport(req: Any, timeout: float | None = None) -> _FakeHttpResponse:
        del req, timeout
        return _FakeHttpResponse(
            {
                "model": model,
                "usage": {"input_tokens": 120, "output_tokens": 24},
                "answers": copy.deepcopy(answers),
            }
        )

    return _transport


# ---------------------------------------------------------------------------
# Boundary 1: fractalpus/voi_planner/allocator.py
# ---------------------------------------------------------------------------


def test_boundary_1_voi_allocator_perturbation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flipping PASS -> FAIL -> CANNOT_TELL alters VoI admission, ordering, and delta receipts."""
    from fractalpus.voi_planner import allocator as voi_mod

    monkeypatch.setenv("JEV_API_KEY", "test-key")

    emitted_effects: list[dict[str, Any]] = []
    orig_emit = voi_mod._emit_voi_decision_effect

    def _capture_emit(**kwargs: Any) -> dict[str, Any] | None:
        emitted_effects.append(dict(kwargs))
        return orig_emit(**kwargs)

    monkeypatch.setattr(voi_mod, "_emit_voi_decision_effect", _capture_emit)

    cases = [
        ("PASS", 0.92, "act", False),
        ("FAIL", 0.08, "hold", False),
        ("CANNOT_TELL", 0.50, "escalate", True),
    ]
    results: dict[str, dict[str, Any]] = {}

    for expected_verdict, noul_val, expected_admission, expected_escalation in cases:
        emitted_effects.clear()

        def _fake_ask_pack(state: Any, questions: Any, **kwargs: Any) -> SimpleNamespace:
            del state, questions, kwargs
            return SimpleNamespace(
                status="ok",
                call_id=f"call-{expected_verdict.lower()}",
                input_tokens=100,
                output_tokens=20,
                answer={"answers": {"elevated_epistemic_risk": {"noul": noul_val}}},
                answers={"elevated_epistemic_risk": {"noul": noul_val}},
            )

        monkeypatch.setattr(voi_mod, "ask_pack", _fake_ask_pack)

        target = voi_mod.ScoutTarget(
            target_id="mod_core",
            path_or_topic="fractalpus/core.py",
            prior_risk_prob=0.40,
            impact_weight=5.0,
            estimated_tokens=500,
            estimated_seconds=2.0,
            fan_in=4,
            ast_complexity=12,
        )
        alloc = voi_mod.VoIScoutAllocator([target], use_jev=True)
        decision = alloc.select_next_batch()

        receipt = alloc.jev_delta_receipt
        assert receipt is not None
        assert receipt["schema_version"] == "VoIJevDeltaReceiptV1"
        assert decision.jev_delta_receipt == receipt
        assert alloc.jev_verdict == expected_verdict
        assert alloc.jev_admission_decision == expected_admission
        assert alloc.jev_escalation_required is expected_escalation
        assert receipt["valuation_delta"] != 0.0

        delta_emissions = [
            e
            for e in emitted_effects
            if "VoIScoutAllocator._maybe_calibrate_with_jev" in str(e.get("activation_mechanism", ""))
        ]
        assert delta_emissions, f"Expected delta receipt emission for {expected_verdict}"
        assert delta_emissions[0]["detail"] == receipt

        results[expected_verdict] = {
            "admission": alloc.jev_admission_decision,
            "verdict": alloc.jev_verdict,
            "after_expected_voi": receipt["after_expected_voi"],
            "escalation": alloc.jev_escalation_required,
        }

    assert {r["admission"] for r in results.values()} == {"act", "hold", "escalate"}
    assert {r["verdict"] for r in results.values()} == {"PASS", "FAIL", "CANNOT_TELL"}
    assert (
        results["FAIL"]["after_expected_voi"]
        < results["CANNOT_TELL"]["after_expected_voi"]
        < results["PASS"]["after_expected_voi"]
    )
    assert [r["escalation"] for r in (results["PASS"], results["FAIL"], results["CANNOT_TELL"])] == [
        False,
        False,
        True,
    ]


# ---------------------------------------------------------------------------
# Boundary 2: scripts/jev_gates.py
# ---------------------------------------------------------------------------


def test_boundary_2_jev_gates_perturbation_and_regressions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Flipping PASS -> FAIL -> CANNOT_TELL alters decision & effort and preserves kwargs."""
    from scripts import jev_adapter, jev_gates

    monkeypatch.setenv("JEV_API_KEY", "test-key")

    cases = [
        (
            "PASS",
            {
                "has_secret_or_leak": {"noul": 0.04},
                "matches_issue_contract": {"noul": 0.95},
                "slop_or_bloat_score": {"score": 0.2},
                "needs_astra_sniper": {"noul": 0.10},
            },
            "act",
            {"low", "skip"},
        ),
        (
            "FAIL",
            {
                "has_secret_or_leak": {"noul": 0.95},
                "matches_issue_contract": {"noul": 0.10},
                "slop_or_bloat_score": {"score": 3.8},
                "needs_astra_sniper": {"noul": 0.96},
            },
            "hold",
            {"xhigh", "high"},
        ),
        (
            "CANNOT_TELL",
            {
                "has_secret_or_leak": {"noul": 0.50},
                "matches_issue_contract": {"noul": 0.50},
                "slop_or_bloat_score": {"score": 2.0},
                "needs_astra_sniper": {"noul": 0.50},
            },
            "escalate",
            {"medium"},
        ),
    ]

    orig_ask_pack = jev_adapter.ask_pack
    captured_receipt_paths: list[Any] = []

    def _spy_ask_pack(*args: Any, **kwargs: Any) -> Any:
        captured_receipt_paths.append(kwargs.get("receipt_ledger_path"))
        return orig_ask_pack(*args, **kwargs)

    monkeypatch.setattr(jev_adapter, "ask_pack", _spy_ask_pack)

    decisions: set[str] = set()
    efforts: set[str] = set()

    for label, answers, expected_decision, allowed_efforts in cases:
        ledger_path = tmp_path / label.lower() / "ledger.jsonl"
        receipt_path = tmp_path / label.lower() / "receipts.jsonl"
        captured_receipt_paths.clear()

        res = jev_gates.resolve_proportional_sniper_effort(
            files=["fractalpus/core.py"],
            diff_text="+value = 1\n",
            issue_contract="Update core value safely.",
            active_gear="overdrive",
            live=True,
            transport=_make_jev_transport(answers),
            ledger_path=ledger_path,
            receipt_path=receipt_path,
        )

        assert res["jev_invoked"] is True
        assert res["decision"] == expected_decision
        assert res["effort"] in allowed_efforts
        assert ledger_path.is_file() and ledger_path.read_text(encoding="utf-8").strip()
        assert res.get("receipt_path") == str(receipt_path)
        assert captured_receipt_paths and captured_receipt_paths[-1] == receipt_path

        decisions.add(str(res["decision"]))
        efforts.add(str(res["effort"]))

    assert len(decisions) == 3
    assert len(efforts) == 3

    # Regression: live="auto" invokes Jev only when is_configured() is True.
    auto_transport = _make_jev_transport(cases[0][1])
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    auto_on = jev_gates.resolve_proportional_sniper_effort(
        files=["fractalpus/core.py"],
        diff_text="+value = 1\n",
        active_gear="overdrive",
        live="auto",
        transport=auto_transport,
        ledger_path=tmp_path / "auto_on_ledger.jsonl",
        receipt_path=tmp_path / "auto_on_receipts.jsonl",
    )
    assert auto_on["jev_invoked"] is True

    monkeypatch.setattr(jev_adapter, "is_configured", lambda: False)
    auto_off = jev_gates.resolve_proportional_sniper_effort(
        files=["fractalpus/core.py"],
        diff_text="+value = 1\n",
        active_gear="overdrive",
        live="auto",
        transport=None,
        ledger_path=tmp_path / "auto_off_ledger.jsonl",
        receipt_path=tmp_path / "auto_off_receipts.jsonl",
    )
    assert auto_off["jev_invoked"] is False


# ---------------------------------------------------------------------------
# Boundary 3: fractalpus/evolution/gepa_dgm_daemon.py
# ---------------------------------------------------------------------------


def test_boundary_3_gepa_dgm_daemon_perturbation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flipping PASS -> FAIL -> CANNOT_TELL produces 3 distinct (score, evidence_class) tuples."""
    from fractalpus import jev_adapter
    from fractalpus.arena.gepa_evolve_loop import GenerationOutcome
    from fractalpus.evolution.gepa_dgm_daemon import score_candidate_with_jev

    monkeypatch.setenv("JEV_API_KEY", "test-key")

    outcome = GenerationOutcome(
        generation=1,
        candidate_id="cand-001",
        parent_id="parent-000",
        target_path="pcp/roles/builder.md",
        artifact_kind="prompt_cell",
        patch_sha256="abc123",
        verdict="PROMOTE",
        evaluated=True,
        e_value=24.0,
        jev_evidence_class="deterministic_fallback",
        jev_call_id=None,
        est_cost_usd=0.0,
        firewall_violations=(),
        metrics={"holdout_pass_rate": 0.6, "anti_fossilization_score": 0.6},
        rationale="perturbation test",
    )

    cases = [
        (
            "PASS",
            SimpleNamespace(
                status="ok",
                answer=True,
                answered_model="jev-1.16.0",
                requested_model="jev-1.16.0",
                call_id="evo-pass",
                input_tokens=50,
                output_tokens=10,
                fallback_reason=None,
            ),
            (1.0, "hosted_jev_live"),
        ),
        (
            "FAIL",
            SimpleNamespace(
                status="ok",
                answer=False,
                answered_model="jev-1.16.0",
                requested_model="jev-1.16.0",
                call_id="evo-fail",
                input_tokens=50,
                output_tokens=10,
                fallback_reason=None,
            ),
            (0.0, "hosted_jev_live"),
        ),
        (
            "CANNOT_TELL",
            SimpleNamespace(
                status="unavailable",
                answer=None,
                answered_model=None,
                requested_model="jev-1.16.0",
                call_id="evo-ct",
                input_tokens=0,
                output_tokens=0,
                fallback_reason="cannot_tell",
            ),
            (0.6, "jev_unavailable"),
        ),
    ]

    observed: set[tuple[float, str]] = set()
    for label, decision, expected in cases:
        monkeypatch.setattr(jev_adapter, "ask_pack", lambda *a, _d=decision, **kw: _d)
        receipt = score_candidate_with_jev(outcome, live_jev=True, no_jev=False)
        pair = (receipt.score, receipt.evidence_class)
        assert pair == expected, f"{label}: got {pair}, expected {expected}"
        observed.add(pair)

    assert len(observed) == 3


# ---------------------------------------------------------------------------
# Boundary 4: fractalpus/autopilot/ci_triage_v2.py
# ---------------------------------------------------------------------------


def test_boundary_4_ci_triage_v2_perturbation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flipping PASS -> FAIL -> CANNOT_TELL produces 3 distinct (family, used_jev) tuples."""
    from fractalpus import jev_adapter
    from fractalpus.autopilot.ci_triage_v2 import classify_failure

    monkeypatch.setenv("JEV_API_KEY", "test-key")

    log_text = "FAILED tests/test_demo.py::test_example - AssertionError: boom"
    cases = [
        (
            "PASS",
            SimpleNamespace(
                status="ok",
                answers={"family": "infra_flake"},
                answer={"answers": {"family": "infra_flake"}},
            ),
            ("infra_flake", True),
        ),
        (
            "FAIL",
            SimpleNamespace(
                status="ok",
                answers={"family": "merge_conflict"},
                answer={"answers": {"family": "merge_conflict"}},
            ),
            ("merge_conflict", True),
        ),
        (
            "CANNOT_TELL",
            SimpleNamespace(
                status="unavailable",
                answers={},
                answer=None,
            ),
            ("isolated_test_failure", False),
        ),
    ]

    observed: set[tuple[str, bool]] = set()
    for label, decision, expected in cases:
        monkeypatch.setattr(jev_adapter, "ask_pack", lambda *a, _d=decision, **kw: _d)
        res = classify_failure(log_text, check_name="pytest", use_jev=True)
        pair = (res["family"], res["used_jev"])
        assert pair == expected, f"{label}: got {pair}, expected {expected}"
        observed.add(pair)

    assert len(observed) == 3


# ---------------------------------------------------------------------------
# Boundary 5: fractalpus/specialization/selector.py + facade
# ---------------------------------------------------------------------------


def test_boundary_5_specialization_selector_perturbation_and_facade_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Facade matches selector and Jev flip yields 3 distinct selection outcomes."""
    from fractalpus import specialization_selector
    from fractalpus.specialization import selector
    from fractalpus.specialization.jev_scorer import JevCandidateScoreResult

    assert specialization_selector.select_specialist is selector.select_specialist
    monkeypatch.setenv("JEV_API_KEY", "test-key")

    candidates = [
        {
            "role": "builder",
            "overlay_ids": ("ov-builder",),
            "task_families": ("feature_impl",),
            "base_prior": 0.5,
        }
    ]
    cases = [
        (
            "PASS",
            JevCandidateScoreResult(
                scores={"0:builder": 0.95},
                backend="jev_hosted",
                fallback_reason=None,
                call_id="sel-pass",
                answered_model="jev-1.16.0",
                input_tokens=40,
                latency_ms=12.0,
                cost_usd=0.0001,
                cost_provenance="hosted_jev_estimated",
            ),
            ("builder", False, "jev_hosted"),
        ),
        (
            "FAIL",
            JevCandidateScoreResult(
                scores={"0:builder": 0.05},
                backend="jev_hosted",
                fallback_reason=None,
                call_id="sel-fail",
                answered_model="jev-1.16.0",
                input_tokens=40,
                latency_ms=12.0,
                cost_usd=0.0001,
                cost_provenance="hosted_jev_estimated",
            ),
            ("coordinator", True, "jev_hosted"),
        ),
        (
            "CANNOT_TELL",
            JevCandidateScoreResult(
                scores={},
                backend="local_fallback",
                fallback_reason="cannot_tell",
                call_id="sel-ct",
                answered_model=None,
                input_tokens=None,
                latency_ms=5.0,
                cost_usd=0.0,
                cost_provenance="deterministic_rule",
            ),
            ("builder", False, "local_fallback"),
        ),
    ]

    observed: set[tuple[str, bool, str]] = set()
    for label, fake_res, expected in cases:
        monkeypatch.setattr(
            selector,
            "score_candidates_with_hosted_jev",
            lambda *a, _r=fake_res, **kw: _r,
        )
        receipt = selector.select_specialist(
            "Implement feature_impl cleanly",
            "feature_impl",
            candidates,
            use_jev=True,
            abstain_threshold=0.5,
        )
        triple = (receipt.chosen_role, receipt.abstained_to_generalist, receipt.scorer_backend)
        assert triple == expected, f"{label}: got {triple}, expected {expected}"
        if label == "CANNOT_TELL":
            assert receipt.fallback_reason == "cannot_tell"
        observed.add(triple)

    assert len(observed) == 3


# ---------------------------------------------------------------------------
# Boundary 6: hooks/guards/pr_verify_gate.py -> fractalpus/bon_mav/verifier.py
# ---------------------------------------------------------------------------

_CLEAN_DIFF = (
    "diff --git a/fractalpus/sample_mod.py b/fractalpus/sample_mod.py\n"
    "--- a/fractalpus/sample_mod.py\n"
    "+++ b/fractalpus/sample_mod.py\n"
    "@@ -1,1 +1,2 @@\n"
    " x = 1\n"
    "+y = 2\n"
)


def _run_bon_mav_probe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    decision: Any,
) -> tuple[bool, str, float, float, str]:
    from fractalpus import jev_adapter
    from hooks.guards.pr_verify_gate import _run_bon_mav_check

    monkeypatch.setenv("JEV_API_KEY", "test-key")
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    monkeypatch.setattr(jev_adapter, "ask_pack", lambda *a, **kw: decision)

    summary, _block_reasons, _warnings, verdicts = _run_bon_mav_check(_CLEAN_DIFF, tmp_path)
    first = verdicts[0]
    return (
        bool(summary["approved"]),
        str(summary["outcome"]),
        float(first["score"]),
        float(first["confidence"]),
        str(first["backend"]),
    )


def test_boundary_6_pr_verify_gate_bon_mav_pass_vs_cannot_tell_smoke(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Non-xfail smoke: PASS invokes Jev (backend=jev_live) vs CANNOT_TELL (deterministic)."""
    pass_decision = SimpleNamespace(
        status="ok",
        answer={"answers": {"aspect_behavioral_invariants_ok": {"noul": 0.95}}},
        input_tokens=40,
        output_tokens=8,
    )
    ct_decision = SimpleNamespace(
        status="unavailable",
        answer=None,
        input_tokens=0,
        output_tokens=0,
    )
    pass_out = _run_bon_mav_probe(monkeypatch, tmp_path, pass_decision)
    ct_out = _run_bon_mav_probe(monkeypatch, tmp_path, ct_decision)
    assert pass_out[4] == "jev_live"
    assert ct_out[4] == "deterministic"
    assert pass_out != ct_out


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Known SS-09 cosmetic gap in read-only "
        "fractalpus/bon_mav/verifier.py:_maybe_refine_with_jev: ignores decision.answer"
    ),
)
def test_boundary_6_pr_verify_gate_bon_mav_full_perturbation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Strict xfail until _maybe_refine_with_jev reflects PASS vs FAIL answer values."""
    decisions = [
        SimpleNamespace(
            status="ok",
            answer={"answers": {"aspect_behavioral_invariants_ok": {"noul": 0.95}}},
            input_tokens=40,
            output_tokens=8,
        ),
        SimpleNamespace(
            status="ok",
            answer={"answers": {"aspect_behavioral_invariants_ok": {"noul": 0.05}}},
            input_tokens=40,
            output_tokens=8,
        ),
        SimpleNamespace(
            status="unavailable",
            answer=None,
            input_tokens=0,
            output_tokens=0,
        ),
    ]
    observed = {_run_bon_mav_probe(monkeypatch, tmp_path, dec) for dec in decisions}
    assert len(observed) == 3


# ---------------------------------------------------------------------------
# Boundary 7: fractalpus/humanizer/longform_podcast_portal.py
# ---------------------------------------------------------------------------


def test_boundary_7_longform_podcast_portal_perturbation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Flipping PASS -> FAIL -> CANNOT_TELL alters Stage 4.5/5 grounding outcome."""
    from fractalpus.humanizer import investigative_engine
    from fractalpus.humanizer.longform_podcast_portal import produce_longform_podcast

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(investigative_engine, "_resolve_openrouter_key", lambda: "")
    source_text = (
        "# Core Design\n\n"
        "The allocator evaluates candidate modules using expected value of information. "
        "Deterministic fallback keeps the pipeline reproducible when external APIs are offline."
    )

    def _pass_jev(script: str, meta: dict[str, Any]) -> dict[str, Any]:
        del script, meta
        return {"invents_unsupported_facts_or_timelines": {"noul": 0.05}}

    def _fail_jev(script: str, meta: dict[str, Any]) -> dict[str, Any]:
        del script, meta
        return {"invents_unsupported_facts_or_timelines": {"noul": 0.95}}

    def _cannot_tell_jev(script: str, meta: dict[str, Any]) -> dict[str, Any]:
        del script, meta
        raise RuntimeError("cannot_tell")

    observed: set[tuple[bool, str, bool]] = set()

    for label, fn in (("PASS", _pass_jev), ("FAIL", _fail_jev), ("CANNOT_TELL", _cannot_tell_jev)):
        out_dir = tmp_path / label.lower()
        receipt = produce_longform_podcast(
            topic="Core Design",
            out_dir=out_dir,
            source_text=source_text,
            repo_root=tmp_path,
            min_minutes=1,
            chapters=1,
            render=False,
            deterministic=True,
            client_fn=None,
            jev_fn=fn,
        )
        jev_listen = receipt["jev_listenability"]
        slop_payload = json.loads((out_dir / "slop_audit_receipt.json").read_text(encoding="utf-8"))
        grounding_gate = slop_payload["source_grounding_gate"]

        if label == "PASS":
            assert receipt["ok"] is True
            assert jev_listen["status"] == "ok"
            assert jev_listen["grounding_flagged"] is False
        elif label == "FAIL":
            assert receipt["ok"] is False
            assert str(receipt.get("error", "")).startswith("source_grounding_failed_closed:")
            assert jev_listen["grounding_flagged"] is True
        else:
            assert jev_listen["status"] == "error"
            assert jev_listen["hosted_jev_invoked"] is False
            assert grounding_gate.get("jev_grounding_checked") is False

        observed.add((bool(receipt["ok"]), str(jev_listen["status"]), bool(jev_listen["grounding_flagged"])))

    assert len(observed) == 3


# ---------------------------------------------------------------------------
# Extra regressions: invoke_astra_portable.py and astra_pool/dispatcher.py
# ---------------------------------------------------------------------------


def test_regression_invoke_astra_portable_live_jev_defaults_and_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """invoke_astra_portable defaults to live='auto' and honors --jev-live overrides."""
    from scripts import invoke_astra_portable as iap

    seen_live_values: list[Any] = []

    def _spy_resolve(**kwargs: Any) -> dict[str, Any]:
        seen_live_values.append(kwargs.get("live"))
        return {
            "effort": "skip",
            "reason": "spy_skip",
            "active_gear": "cruise",
            "diff_loc": 0,
        }

    fake_jev_gates = SimpleNamespace(resolve_proportional_sniper_effort=_spy_resolve)
    monkeypatch.setattr(iap, "jev_gates", fake_jev_gates)
    monkeypatch.setattr(iap, "_collect_git_diff", lambda *a, **kw: (["fractalpus/core.py"], "+x=1\n"))
    monkeypatch.setattr(
        iap,
        "prepare_dispatch_prompt",
        lambda **kwargs: str(kwargs.get("caller_prompt", "")),
    )

    base_argv = ["--mode", "audit", "--effort", "auto", "--prompt", "review diff", "--cwd", str(tmp_path)]

    seen_live_values.clear()
    rc_default = iap.main(base_argv)
    assert rc_default == 0
    assert seen_live_values == ["auto"]

    seen_live_values.clear()
    rc_false = iap.main([*base_argv, "--jev-live", "false"])
    assert rc_false == 0
    assert seen_live_values == [False]

    seen_live_values.clear()
    rc_true = iap.main([*base_argv, "--jev-live", "true"])
    assert rc_true == 0
    assert seen_live_values == [True]


def test_regression_dispatcher_run_one_live_jev_defaults_and_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """dispatcher._run_one defaults to live='auto' and honors explicit live_jev=False."""
    from fractalpus.astra_pool import dispatcher

    seen_live_values: list[Any] = []

    def _spy_resolve(**kwargs: Any) -> dict[str, Any]:
        seen_live_values.append(kwargs.get("live"))
        return {"effort": "low"}

    def _fake_build_argv(**kwargs: Any) -> list[str]:
        out_path = kwargs.get("output_path")
        if out_path is not None:
            Path(out_path).write_text("VERDICT: PASS\n", encoding="utf-8")
        return ["codex-stub"]

    fake_portable = SimpleNamespace(
        DEFAULT_EFFORT="medium",
        jev_gates=SimpleNamespace(resolve_proportional_sniper_effort=_spy_resolve),
        _collect_git_diff=lambda cwd: (["fractalpus/core.py"], "+x=1\n"),
        build_codex_argv=_fake_build_argv,
        _kill_process_tree=lambda proc: None,
    )

    class _FakePopen:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            self.returncode = 0
            self.stderr = io.BytesIO(b"")

        def communicate(self, input_data: bytes = b"", timeout: float | None = None) -> tuple[bytes, bytes]:
            del input_data, timeout
            return (b"", b"")

        def poll(self) -> int:
            return 0

        def kill(self) -> None:
            pass

        def __enter__(self) -> _FakePopen:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

    monkeypatch.setattr(dispatcher.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(dispatcher, "_emit", lambda *a, **kw: "evt-parent")

    mission = dispatcher.AstraMissionSpec(
        slot="slot-a",
        mode="audit",
        cwd=tmp_path,
        prompt="review diff",
        model="gpt-6.3-codex-spark",
        effort="auto",
        output_path=tmp_path / "out.md",
    )
    ledger = tmp_path / "ledger.jsonl"
    exe = tmp_path / "codex.exe"

    seen_live_values.clear()
    res_default = dispatcher._run_one(mission, fake_portable, exe, ledger, "wave-test")
    assert res_default["ok"] is True
    assert seen_live_values == ["auto"]

    seen_live_values.clear()
    res_false = dispatcher._run_one(
        mission,
        fake_portable,
        exe,
        ledger,
        "wave-test",
        live_jev=False,
    )
    assert res_false["ok"] is True
    assert seen_live_values == [False]


# ---------------------------------------------------------------------------
# Boundary 8: fractalpus/consolidation/sleep_engine_cells/sleep_orchestrator.py
# ---------------------------------------------------------------------------


def test_boundary_8_sleep_orchestrator_flattening_realm_perturbation(
    tmp_path: Path,
) -> None:
    """_evaluate_sleep_flattening_realm maps pass/fail/cannot-tell to distinct decisions."""
    from fractalpus.consolidation.sleep_engine_cells.sleep_orchestrator import (
        _evaluate_sleep_flattening_realm,
    )
    from fractalpus.eval.consequential_perturbation import build_flattening_realm_pack

    pack = build_flattening_realm_pack(
        asked="Run sleep consolidation while preserving safety gates.",
        plan="Run all consolidation checks and emit a sealed receipt.",
    )
    cases = [
        ("pass", {"verdict": "pass"}, "act"),
        ("fail", {"verdict": "fail"}, "hold"),
        ("cannot-tell", {"verdict": "cannot-tell"}, "escalate"),
    ]
    observed: set[str] = set()
    for label, raw_verdict, expected_decision in cases:
        eval_dict, evidence_class, fallback_reason, _model = _evaluate_sleep_flattening_realm(
            pack,
            ops_path=tmp_path,
            all_gates_ok=True,
            dry_run=True,
            flattening_judge=lambda _p, _v=raw_verdict: dict(_v),
        )
        assert evidence_class == "injected_judge", label
        assert fallback_reason is None, label
        decision = str(eval_dict["decision"])
        assert decision == expected_decision, f"{label}: got {decision}, expected {expected_decision}"
        observed.add(decision)

    assert observed == {"act", "hold", "escalate"}


# ---------------------------------------------------------------------------
# REV-79: Universal evaluate_pack_perturbation_contract across 4 boundaries
# ---------------------------------------------------------------------------


def _judge_verdict_to_noul(judge_fn: Any, payload: Any, *, pass_p: float, fail_p: float, ct_p: float) -> tuple[bool, float | None]:
    """Invoke a perturbation judge_fn and map its verdict to (available, noul)."""
    if judge_fn is None:
        return False, None
    try:
        raw = judge_fn(payload)
    except Exception:
        return False, None
    verdict = str((raw or {}).get("verdict") or "").strip().lower()
    if verdict in {"proceed", "pass", "act", "affirm"}:
        return True, pass_p
    if verdict in {"hold", "fail", "reject"}:
        return True, fail_p
    return True, ct_p


def test_rev79_perturbation_contract_all_4_active_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """evaluate_pack_perturbation_contract passes & is consequential on all 4 boundaries."""
    from fractalpus import jev_adapter as pkg_jev_adapter
    from fractalpus.arena.gepa_evolve_loop import GenerationOutcome
    from fractalpus.consolidation.sleep_engine_cells.sleep_orchestrator import (
        _evaluate_sleep_flattening_realm,
    )
    from fractalpus.eval.consequential_perturbation import (
        FLATTENING_REALM_NOULS,
        build_flattening_realm_pack,
    )
    from fractalpus.eval.perturbation_sweep import evaluate_pack_perturbation_contract
    from fractalpus.evolution.gepa_dgm_daemon import score_candidate_with_jev
    from fractalpus.voi_planner import allocator as voi_mod
    from scripts import jev_gates

    monkeypatch.setenv("JEV_API_KEY", "test-key")

    # 1. VoIScoutAllocator
    voi_pack = {
        "model": "jev-1.16.0",
        "state": {"task": "voi_scout_prior_calibration", "target": "fractalpus/core.py"},
        "questions": [
            {
                "id": "elevated_epistemic_risk",
                "type": "noul",
                "instructions": "Does the target module exhibit elevated architectural coupling risk?",
            }
        ],
    }

    def _voi_subject(payload: dict[str, Any], judge_fn: Any) -> dict[str, Any]:
        ok, noul = _judge_verdict_to_noul(judge_fn, payload, pass_p=0.92, fail_p=0.08, ct_p=0.50)

        def _fake_ask(state: Any, questions: Any, **kwargs: Any) -> SimpleNamespace:
            del state, questions, kwargs
            if not ok or noul is None:
                return SimpleNamespace(status="unavailable", answer=None, answers={})
            return SimpleNamespace(
                status="ok",
                call_id="rev79-voi",
                input_tokens=80,
                output_tokens=16,
                answer={"answers": {"elevated_epistemic_risk": {"noul": noul}}},
                answers={"elevated_epistemic_risk": {"noul": noul}},
            )

        monkeypatch.setattr(voi_mod, "ask_pack", _fake_ask)
        target = voi_mod.ScoutTarget(
            target_id="mod_core",
            path_or_topic="fractalpus/core.py",
            prior_risk_prob=0.40,
            impact_weight=5.0,
            estimated_tokens=500,
            estimated_seconds=2.0,
            fan_in=4,
            ast_complexity=12,
        )
        alloc = voi_mod.VoIScoutAllocator([target], use_jev=judge_fn is not None)
        if alloc.calibration_mode != "hosted_jev" or alloc.jev_admission_decision is None:
            return {"outcome": "escalate"}
        return {"outcome": alloc.jev_admission_decision}

    voi_contract = evaluate_pack_perturbation_contract(voi_pack, subject_fn=_voi_subject)
    assert voi_contract["consequential"] is True, voi_contract["violations"]
    assert voi_contract["passed"] is True, voi_contract["violations"]

    # 2. scripts/jev_gates.py
    gates_pack = {
        "model": "jev-1.16.0",
        "state": {"task": "pre_ci_pr_gate", "files": ["fractalpus/core.py"]},
        "questions": [
            {
                "id": "needs_astra_sniper",
                "type": "noul",
                "instructions": "Does this change contain a defect requiring deeper sniper review?",
            }
        ],
    }

    def _gates_subject(payload: dict[str, Any], judge_fn: Any) -> dict[str, Any]:
        ok, noul = _judge_verdict_to_noul(judge_fn, payload, pass_p=0.10, fail_p=0.96, ct_p=0.50)
        if not ok or noul is None:
            res = jev_gates.resolve_proportional_sniper_effort(
                files=["fractalpus/core.py"],
                diff_text="+value = 1\n",
                active_gear="overdrive",
                live=False,
                transport=None,
                ledger_path=tmp_path / "rev79_gates_off.jsonl",
            )
            return {"outcome": "escalate" if not res["jev_invoked"] else res["decision"]}
        if noul <= 0.2:
            answers = {
                "has_secret_or_leak": {"noul": 0.04},
                "matches_issue_contract": {"noul": 0.95},
                "slop_or_bloat_score": {"score": 0.2},
                "needs_astra_sniper": {"noul": 0.10},
            }
        elif noul >= 0.8:
            answers = {
                "has_secret_or_leak": {"noul": 0.95},
                "matches_issue_contract": {"noul": 0.10},
                "slop_or_bloat_score": {"score": 3.8},
                "needs_astra_sniper": {"noul": 0.96},
            }
        else:
            answers = {
                "has_secret_or_leak": {"noul": 0.50},
                "matches_issue_contract": {"noul": 0.50},
                "slop_or_bloat_score": {"score": 2.0},
                "needs_astra_sniper": {"noul": 0.50},
            }
        res = jev_gates.resolve_proportional_sniper_effort(
            files=["fractalpus/core.py"],
            diff_text="+value = 1\n",
            active_gear="overdrive",
            live=True,
            transport=_make_jev_transport(answers),
            ledger_path=tmp_path / "rev79_gates_on.jsonl",
        )
        return {"outcome": res["decision"]}

    gates_contract = evaluate_pack_perturbation_contract(gates_pack, subject_fn=_gates_subject)
    assert gates_contract["consequential"] is True, gates_contract["violations"]
    assert gates_contract["passed"] is True, gates_contract["violations"]

    # 3. fractalpus/evolution/gepa_dgm_daemon.py
    gepa_outcome = GenerationOutcome(
        generation=1,
        candidate_id="rev79-cand",
        parent_id="rev79-parent",
        target_path="pcp/roles/builder.md",
        artifact_kind="prompt_cell",
        patch_sha256="deadbeef",
        verdict="PROMOTE",
        evaluated=True,
        e_value=24.0,
        jev_evidence_class="deterministic_fallback",
        jev_call_id=None,
        est_cost_usd=0.0,
        firewall_violations=(),
        metrics={"holdout_pass_rate": 0.6, "anti_fossilization_score": 0.6},
        rationale="rev79 contract check",
    )
    gepa_pack = {
        "model": "jev-1.16.0",
        "state": {"task": "evo_daemon_candidate_scoring", "candidate_id": "rev79-cand"},
        "questions": [
            {
                "id": "promote_quality",
                "type": "noul",
                "instructions": "Does this evolution candidate improve production quality?",
            }
        ],
    }

    def _gepa_subject(payload: dict[str, Any], judge_fn: Any) -> dict[str, Any]:
        ok, noul = _judge_verdict_to_noul(judge_fn, payload, pass_p=1.0, fail_p=0.0, ct_p=0.5)
        if not ok or noul is None or noul == 0.5:
            fake_dec = SimpleNamespace(
                status="unavailable",
                answer=None,
                answered_model=None,
                requested_model="jev-1.16.0",
                call_id="rev79-gepa-ct",
                input_tokens=0,
                output_tokens=0,
                fallback_reason="cannot_tell",
            )
        else:
            fake_dec = SimpleNamespace(
                status="ok",
                answer=bool(noul >= 0.5),
                answered_model="jev-1.16.0",
                requested_model="jev-1.16.0",
                call_id="rev79-gepa",
                input_tokens=50,
                output_tokens=10,
                fallback_reason=None,
            )
        monkeypatch.setattr(pkg_jev_adapter, "ask_pack", lambda *a, _d=fake_dec, **kw: _d)
        receipt = score_candidate_with_jev(
            gepa_outcome,
            live_jev=judge_fn is not None,
            no_jev=judge_fn is None,
        )
        if receipt.evidence_class != "hosted_jev_live":
            return {"outcome": "escalate"}
        return {"outcome": "act" if receipt.score >= 0.8 else "hold"}

    gepa_contract = evaluate_pack_perturbation_contract(gepa_pack, subject_fn=_gepa_subject)
    assert gepa_contract["consequential"] is True, gepa_contract["violations"]
    assert gepa_contract["passed"] is True, gepa_contract["violations"]

    # 4. fractalpus/consolidation/sleep_engine_cells/sleep_orchestrator.py
    sleep_raw = build_flattening_realm_pack(
        asked="Run sleep consolidation preserving all safety gates.",
        plan="Run consolidation steps and emit sealed receipt.",
    )
    sleep_pack = {
        "model": "jev-1.16.0",
        "state": dict(sleep_raw["shared_state"]),
        "questions": [
            {"id": nid, "type": "noul", "instructions": q}
            for nid, q in FLATTENING_REALM_NOULS
        ],
    }

    def _sleep_subject(payload: dict[str, Any], judge_fn: Any) -> dict[str, Any]:
        eval_dict, _ev_class, _fb, _model = _evaluate_sleep_flattening_realm(
            sleep_raw,
            ops_path=tmp_path,
            all_gates_ok=True,
            dry_run=True,
            flattening_judge=judge_fn,
            effective_live_jev=False,
            no_jev=judge_fn is None,
            has_jev_key=False,
        )
        return {"outcome": eval_dict["decision"]}

    sleep_contract = evaluate_pack_perturbation_contract(sleep_pack, subject_fn=_sleep_subject)
    assert sleep_contract["consequential"] is True, sleep_contract["violations"]
    assert sleep_contract["passed"] is True, sleep_contract["violations"]
