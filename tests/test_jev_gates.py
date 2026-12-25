"""Unit and integration tests for Wave 8.5 / Epic E2 (#182) Jev System-1 Gates."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
from unittest import mock

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import jev_adapter  # noqa: E402
import jev_gates  # noqa: E402
import routing_bandit  # noqa: E402
import rsi_propose  # noqa: E402


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


class TestJevAdapterIntegration(unittest.TestCase):
    def test_exports_shadow_functions(self) -> None:
        self.assertTrue(callable(jev_adapter.judge_routing))
        self.assertTrue(callable(jev_adapter.judge_diff_risk))
        self.assertTrue(callable(jev_adapter.shadow_judge))

    def test_routing_bandit_calls_adapter_with_stub_transport(self) -> None:
        calls: list[str] = []

        def fake_opener(req, timeout=5.0):
            calls.append(req.full_url)
            return _FakeHTTPResponse(
                {
                    "model": "jev-1.16.0",
                    "answers": {
                        "needs_escalation": {"type": "noul", "noul": 0.15},
                        "recommended_tier": {
                            "type": "choice",
                            "choice": "worker",
                            "confidence": 0.9,
                            "probabilities": {"worker": 0.9, "l2": 0.08, "peer_sniper": 0.02},
                        },
                    },
                    "usage": {"input_tokens": 120, "output_tokens": 24},
                }
            )

        with mock.patch.dict("os.environ", {"JEV_API_KEY": "test-placeholder-key"}, clear=False):
            res_rec = routing_bandit._maybe_run_jev_shadow(
                "recommend",
                {"task": "edit docs"},
                live=True,
                transport=fake_opener,
            )
            res_diff = routing_bandit._maybe_run_jev_shadow(
                "diff_risk",
                {"files": ["scripts/jev_adapter.py"]},
                live=True,
                transport=fake_opener,
            )

        self.assertEqual(len(calls), 2)
        self.assertTrue(res_rec["jev_invoked"])
        self.assertEqual(res_rec["jev_status"], "ok")
        self.assertIsNone(res_rec["fallback_reason"])
        self.assertTrue(res_diff["jev_invoked"])
        self.assertEqual(res_diff["jev_status"], "ok")

    def test_fallback_telemetry_on_dry_run_and_invalid(self) -> None:
        dry = routing_bandit._maybe_run_jev_shadow("recommend", {"task": "x"}, live=False)
        self.assertFalse(dry["jev_invoked"])
        self.assertEqual(dry["jev_status"], "unavailable")
        self.assertEqual(dry["fallback_reason"], "dry_run")

        with mock.patch.object(jev_adapter, "judge_routing", return_value="not-a-dict"):
            inv = routing_bandit._maybe_run_jev_shadow("recommend", {"task": "x"})
        self.assertFalse(inv["jev_invoked"])
        self.assertEqual(inv["jev_status"], "invalid")
        self.assertIn("expected mapping", inv["fallback_reason"])

        with mock.patch.object(
            jev_adapter,
            "judge_routing",
            return_value={
                "status": "stale",
                "jev_invoked": True,
                "jev_status": "stale",
                "fallback_reason": "state_digest_mismatch",
            },
        ):
            stale = routing_bandit._maybe_run_jev_shadow("recommend", {"task": "x"})
        self.assertTrue(stale["jev_invoked"])
        self.assertEqual(stale["jev_status"], "stale")
        self.assertEqual(stale["fallback_reason"], "state_digest_mismatch")

    def test_winreg_fallback_returns_none_safely_when_unavailable(self) -> None:
        with mock.patch.dict("os.environ", {"JEV_API_KEY": "", "JEV_API_KEY_FILE": ""}, clear=False):
            with mock.patch.object(jev_adapter, "_read_winreg_key", return_value="reg-key-placeholder"):
                key, source = jev_adapter.resolve_api_key(local_config_path=Path("nonexistent_local.json"))
        self.assertEqual(key, "reg-key-placeholder")
        self.assertEqual(source, "winreg")


class TestJevGates(unittest.TestCase):
    def test_context_assembly_and_rubrics(self) -> None:
        slice_obj = jev_gates.build_evidence_slice(
            task="audit",
            files=["a\\b.py"],
            diff_chunk="x" * 100,
            max_diff_chars=20,
        )
        self.assertEqual(slice_obj["files"], ["a/b.py"])
        self.assertTrue(slice_obj["diff_truncated"])
        self.assertEqual(len(slice_obj["diff_chunk"]), 20)
        self.assertEqual(jev_gates.noul_question("q1", "inst")["type"], "noul")
        self.assertEqual(jev_gates.choice_question("q2", "inst", {"a": "A"})["type"], "choice")
        self.assertEqual(jev_gates.score_question("q3", "inst", ["0", "1"])["type"], "score")

    def test_compose_gate_decision_and_aggregation(self) -> None:
        uncertain = jev_gates.compose_gate_decision(
            companion_noul=0.50,
            choice_probabilities={"a": 0.55, "b": 0.45},
            score_probabilities=[0.5, 0.0, 0.0, 0.0, 0.5],
        )
        self.assertTrue(uncertain["escalate"])
        self.assertIn("companion_noul_uncertain", uncertain["reasons"])
        self.assertIn("low_choice_separation", uncertain["reasons"])
        self.assertIn("low_score_mad_confidence", uncertain["reasons"])

        clear = jev_gates.compose_gate_decision(
            companion_noul=0.90,
            choice_probabilities={"a": 0.90, "b": 0.10},
            score_probabilities=[0.0, 0.0, 0.0, 0.0, 1.0],
        )
        self.assertFalse(clear["escalate"])
        self.assertEqual(clear["companion_band"], "yes")

        agg = jev_gates.aggregate_chunk_scores(
            [
                {"risk": 0.1, "ok": 0.9},
                {"risk": 0.8, "ok": 0.4},
            ],
            risk_keys=("risk",),
            positive_keys=("ok",),
        )
        self.assertEqual(agg["risk"], 0.8)
        self.assertEqual(agg["ok"], 0.4)

    def test_pr_gate_and_done_audit_dry_run(self) -> None:
        pr_res = jev_gates.evaluate_pr_gate(
            files=["hooks/guard.py"],
            diff_text="+ api_key = '1234567890abcdef'\n",
            live=False,
        )
        self.assertFalse(pr_res["jev_invoked"])
        self.assertEqual(pr_res["jev_status"], "unavailable")
        self.assertTrue(pr_res["has_secret_or_leak"])
        self.assertTrue(pr_res["needs_astra_sniper"])

        done_bad = jev_gates.audit_done_receipt(
            {"status": "completed", "live_verified": True},
            live=False,
        )
        self.assertTrue(done_bad["unit_only_claiming_live"])
        self.assertFalse(done_bad["caught_defect"])
        self.assertFalse(done_bad["decision_changed"])
        self.assertEqual(done_bad["missing_keys"], [])

    def test_brier_score_float_outcome_not_coerced_to_bool(self) -> None:
        self.assertAlmostEqual(jev_gates.compute_brier_score(0.3, 0.3), 0.0, places=6)
        self.assertAlmostEqual(jev_gates.compute_brier_score(0.8, 0.3), 0.25, places=6)
        self.assertAlmostEqual(jev_gates.compute_brier_score(0.8, True), 0.04, places=6)
        self.assertAlmostEqual(jev_gates.compute_brier_score(0.2, False), 0.04, places=6)
        with self.assertRaises(ValueError):
            jev_gates.compute_brier_score(0.5, "0.5")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            jev_gates.compute_brier_score(0.5, 1.5)
        with self.assertRaises(ValueError):
            jev_gates.compute_brier_score(0.5, float("nan"))

    def test_core_code_globs_tightened_for_cul(self) -> None:
        self.assertFalse(
            any(jev_gates.match_glob("docs/calculus.md", g) for g in jev_gates.CORE_CODE_GLOBS)
        )
        self.assertTrue(
            any(jev_gates.match_glob("src/cul/engine.py", g) for g in jev_gates.CORE_CODE_GLOBS)
        )
        self.assertTrue(
            any(jev_gates.match_glob("fractalpus/cul/core.py", g) for g in jev_gates.CORE_CODE_GLOBS)
        )
        self.assertTrue(
            any(jev_gates.match_glob("scripts/cul_runner.py", g) for g in jev_gates.CORE_CODE_GLOBS)
        )

    def test_done_audit_questions_delegate_to_adapter(self) -> None:
        qs = jev_gates.build_done_audit_questions()
        adapter_qs = jev_adapter.build_done_audit_questions()
        self.assertEqual([q["id"] for q in qs], [q["id"] for q in adapter_qs])
        self.assertIn("evidence_sufficient", [q["id"] for q in qs])

    def test_partial_live_answers_not_labeled_ok(self) -> None:
        def pr_partial_opener(req, timeout=5.0):
            return _FakeHTTPResponse(
                {
                    "model": "jev-1.16.0",
                    "answers": {
                        "has_secret_or_leak": {"type": "noul", "noul": 0.05},
                        "slop_or_bloat_score": {"type": "score", "score": 0.5},
                    },
                    "usage": {"input_tokens": 50},
                }
            )

        with mock.patch.dict("os.environ", {"JEV_API_KEY": "test-placeholder-key"}, clear=False):
            pr_res = jev_gates.evaluate_pr_gate(
                files=["scripts/a.py"],
                diff_text="+ x = 1\n",
                live=True,
                transport=pr_partial_opener,
                ledger_path=None,
            )
        self.assertEqual(pr_res["jev_status"], "partial")
        self.assertEqual(pr_res["fallback_reason"], "partial_answers")
        self.assertEqual(pr_res["missing_keys"], ["matches_issue_contract", "needs_astra_sniper"])

        def done_partial_opener(req, timeout=5.0):
            return _FakeHTTPResponse(
                {
                    "model": "jev-1.16.0",
                    "answers": {
                        "claims_match_receipts": {"type": "noul", "noul": 0.9},
                    },
                    "usage": {"input_tokens": 40},
                }
            )

        with mock.patch.dict("os.environ", {"JEV_API_KEY": "test-placeholder-key"}, clear=False):
            done_res = jev_gates.audit_done_receipt(
                {"status": "completed", "pytest_exit_code": 0},
                live=True,
                transport=done_partial_opener,
                ledger_path=None,
            )
        self.assertEqual(done_res["jev_status"], "partial")
        self.assertEqual(done_res["fallback_reason"], "partial_answers")
        self.assertEqual(done_res["missing_keys"], ["evidence_sufficient", "unit_only_claiming_live"])

    def test_caller_scope_and_parent_event_id_forwarding(self) -> None:
        seen: list[dict] = []

        def fake_ask_pack(state, questions, model=None, base_url=None, opener=None, caller_scope=None, parent_event_id=None):
            seen.append({"caller_scope": caller_scope, "parent_event_id": parent_event_id})
            return jev_adapter.JevDecision(
                status="ok",
                answer={
                    "answers": {
                        "has_secret_or_leak": {"noul": 0.05},
                        "matches_issue_contract": {"noul": 0.9},
                        "slop_or_bloat_score": {"score": 0.0},
                        "needs_astra_sniper": {"noul": 0.1},
                        "claims_match_receipts": {"noul": 0.9},
                        "unit_only_claiming_live": {"noul": 0.05},
                        "evidence_sufficient": {"noul": 0.9},
                    }
                },
                requested_model="jev-1.16.0",
                answered_model="jev-1.16.0",
                state_digest="abc",
                latency_ms=10,
                attempts=1,
                input_tokens=20,
                fallback_reason=None,
            )

        with mock.patch.object(jev_gates.jev_adapter, "ask_pack", side_effect=fake_ask_pack):
            pr_res = jev_gates.evaluate_pr_gate(
                files=["README.md"],
                live=True,
                parent_event_id="evt-123",
                ledger_path=None,
            )
            done_res = jev_gates.audit_done_receipt(
                {"status": "completed", "pytest_exit_code": 0},
                live=True,
                parent_event_id="evt-456",
                ledger_path=None,
            )

        self.assertEqual(pr_res["jev_status"], "ok")
        self.assertEqual(pr_res["missing_keys"], [])
        self.assertEqual(done_res["jev_status"], "ok")
        self.assertEqual(done_res["missing_keys"], [])
        self.assertEqual(seen[0], {"caller_scope": "jev_gates.pr_gate", "parent_event_id": "evt-123"})
        self.assertEqual(seen[1], {"caller_scope": "jev_gates.done_audit", "parent_event_id": "evt-456"})

    def test_summarize_jev_value_and_offline_compat_wrapper(self) -> None:
        summary = jev_gates.summarize_jev_value([
            {"record_type": "jev_gate_call", "mode": "live", "shadow": False, "estimated_usd_cost": 0.001, "caught_defect": True},
            {"record_type": "effort_route", "mode": "dry_run", "shadow": False, "estimated_usd_cost": 0.0},
            {"record_type": "astra_effort_route", "mode": "live", "shadow": False, "estimated_usd_cost": 0.05},
        ])
        self.assertEqual(summary["total_calls"], 2)
        self.assertEqual(summary["live_calls"], 1)
        self.assertEqual(summary["dry_run_calls"], 1)
        self.assertEqual(summary["caught_defect"], 1)
        self.assertAlmostEqual(summary["estimated_usd_cost"], 0.001, places=6)

        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "should_not_exist.jsonl"
            res = jev_gates.resolve_proportional_sniper_effort(
                files=["scripts/a.py"],
                live=True,
                transport=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must stay offline")),
                ledger_path=ledger,
            )
            self.assertFalse(res["jev_invoked"])
            self.assertFalse(res["ledger_written"])
            self.assertFalse(ledger.exists())

    def test_brier_calibration_logging(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / ".ops" / "routing_ledger.jsonl"
            rec = jev_gates.log_brier_calibration(
                ledger,
                gate="pr_gate",
                question_id="needs_astra_sniper",
                predicted_prob=0.8,
                outcome=True,
            )
            self.assertIsNotNone(rec)
            self.assertAlmostEqual(rec["brier_score"], 0.04, places=5)
            lines = ledger.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["record_type"], "brier_calibration")

    def test_rsi_propose_triage_scars_dedup_and_rank(self) -> None:
        import tempfile

        scars = [
            {"id": "s1", "signature": "ci_fail:timeout", "severity": "P0", "frequency": 2},
            {"id": "s2", "signature": "ci_fail:timeout", "severity": "P1", "frequency": 1},
            {"id": "s3", "signature": "doc:typo", "severity": "P2", "frequency": 1},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / ".ops" / "routing_ledger.jsonl"
            triaged = rsi_propose.triage_scars(
                scars,
                ledger_path=ledger,
                live=False,
                outcomes={"ci-fail-timeout": True},
            )
            self.assertEqual(len(triaged), 2)
            self.assertEqual(triaged[0]["dedup_key"], "ci-fail-timeout")
            self.assertEqual(triaged[0]["frequency"], 3)
            self.assertGreater(triaged[0]["roi_score"], triaged[1]["roi_score"])
            self.assertTrue(ledger.exists())


class TestJevGatesExplain(unittest.TestCase):
    def test_build_effort_explain_structure(self) -> None:
        effort_res = jev_gates.resolve_proportional_sniper_effort(
            files=["docs/README.md"],
            diff_text="+ line\n",
            live=False,
            ledger_path=None,
        )
        explained = jev_gates.build_effort_explain(effort_res, files=["docs/README.md"])
        self.assertEqual(set(explained.keys()), {"inputs", "matched_rule", "pass_decay", "result"})
        self.assertIn("gear_envelope", explained["matched_rule"])
        self.assertIn(explained["result"]["effort"], {"skip", "low", "medium", "high", "xhigh"})

    def test_build_effort_explain_deterministic(self) -> None:
        effort_res = jev_gates.resolve_proportional_sniper_effort(
            files=["scripts/jev_gates.py"],
            diff_text="+ change\n",
            live=False,
            ledger_path=None,
        )
        first = jev_gates.build_effort_explain(effort_res, files=["scripts/jev_gates.py"])
        second = jev_gates.build_effort_explain(effort_res, files=["scripts/jev_gates.py"])
        self.assertEqual(first, second)

    def test_build_effort_explain_pass_decay_skip(self) -> None:
        effort_res = jev_gates.resolve_proportional_sniper_effort(
            files=["scripts/jev_gates.py"],
            diff_text="+ change\n",
            pass_index=2,
            deterministic_green=True,
            live=False,
            ledger_path=None,
        )
        explained = jev_gates.build_effort_explain(effort_res, files=["scripts/jev_gates.py"])
        self.assertTrue(explained["pass_decay"]["decay_applied"])
        self.assertEqual(explained["pass_decay"]["cap"], "skip")
        self.assertEqual(explained["result"]["effort"], "skip")

    def test_cli_explain_pr_gate(self) -> None:
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = jev_gates.main(["--explain", "pr-gate", "--files", "docs/README.md"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(set(payload.keys()), {"inputs", "matched_rule", "pass_decay", "result"})

    def test_cli_explain_smoke(self) -> None:
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = jev_gates.main(["--explain", "smoke"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(set(payload.keys()), {"inputs", "matched_rule", "pass_decay", "result"})

    def test_cli_smoke_backward_compatible_without_explain(self) -> None:
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = jev_gates.main(["smoke"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertIn("verdicts", payload)
        self.assertIn("jev_status", payload)
        self.assertNotIn("matched_rule", payload)


class TestJevGatesFormatTable(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str]:
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = jev_gates.main(argv)
        return rc, buf.getvalue()

    def test_cli_format_table_explain_pr_gate(self) -> None:
        rc, out = self._run_cli(["--format", "table", "--explain", "pr-gate", "--files", "docs/README.md"])
        self.assertEqual(rc, 0)
        self.assertFalse(out.lstrip().startswith("{"))
        self.assertIn(" | ", out)
        self.assertIn("matched_rule.reason", out)
        self.assertIn("result.effort", out)
        self.assertIn("pass_decay.pass_index", out)
        self.assertIn("active_gear", out)

    def test_cli_format_table_explain_smoke(self) -> None:
        rc, out = self._run_cli(["--format", "table", "--explain", "smoke"])
        self.assertEqual(rc, 0)
        self.assertFalse(out.lstrip().startswith("{"))
        self.assertIn(" | ", out)
        self.assertIn("matched_rule.reason", out)
        self.assertIn("result.effort", out)

    def test_cli_format_table_pr_gate(self) -> None:
        rc, out = self._run_cli(["--format", "table", "pr-gate", "--files", "docs/README.md"])
        self.assertEqual(rc, 0)
        self.assertFalse(out.lstrip().startswith("{"))
        self.assertIn("pr_gate", out)

    def test_cli_format_table_smoke(self) -> None:
        rc, out = self._run_cli(["--format", "table", "smoke"])
        self.assertEqual(rc, 0)
        self.assertFalse(out.lstrip().startswith("{"))
        self.assertIn("pr_gate", out)

    def test_cli_format_table_route_ticket(self) -> None:
        rc, out = self._run_cli(
            ["--format", "table", "route-ticket", "--title", "Fix typo", "--files", "README.md"]
        )
        self.assertEqual(rc, 0)
        self.assertFalse(out.lstrip().startswith("{"))
        self.assertIn("topology", out)
        self.assertIn("gear", out)
        self.assertIn("astra_effort", out)

    def test_cli_format_json_and_default_smoke_backward_compatible(self) -> None:
        rc_explicit, out_explicit = self._run_cli(["--format", "json", "smoke"])
        self.assertEqual(rc_explicit, 0)
        payload_explicit = json.loads(out_explicit)
        self.assertIn("verdicts", payload_explicit)
        self.assertIn("jev_status", payload_explicit)

        rc_default, out_default = self._run_cli(["smoke"])
        self.assertEqual(rc_default, 0)
        payload_default = json.loads(out_default)
        self.assertIn("verdicts", payload_default)
        self.assertIn("jev_status", payload_default)


class TestDefA403Diagnostics(unittest.TestCase):
    def test_append_routing_ledger_record_logs_warning_on_oserror(self) -> None:
        with mock.patch.object(Path, "open", side_effect=OSError("disk full")):
            with self.assertLogs(jev_gates.logger.name, level="WARNING") as cm:
                ok = jev_gates._append_routing_ledger_record(
                    Path("nonexistent_dir") / "ledger.jsonl",
                    {"record_type": "jev_gate_call"},
                )
        self.assertFalse(ok)
        joined = "\n".join(cm.output)
        self.assertIn("OSError", joined)
        self.assertIn("ledger.jsonl", joined)

    def test_append_routing_ledger_record_none_path_no_crash_no_warning(self) -> None:
        with self.assertNoLogs(jev_gates.logger.name, level="WARNING"):
            ok = jev_gates._append_routing_ledger_record(None, {"record_type": "jev_gate_call"})
        self.assertFalse(ok)

    def test_pr_gate_and_done_audit_log_warning_when_ledger_write_fails(self) -> None:
        fake_ledger = Path("fake_dir") / "ledger.jsonl"
        with mock.patch.object(jev_gates, "_append_routing_ledger_record", return_value=False):
            with self.assertLogs(jev_gates.logger.name, level="WARNING") as cm_pr:
                res_pr = jev_gates.evaluate_pr_gate(
                    diff_text="+x = 1",
                    files=["scripts/jev_gates.py"],
                    live=False,
                    ledger_path=fake_ledger,
                )
            with self.assertLogs(jev_gates.logger.name, level="WARNING") as cm_done:
                res_done = jev_gates.audit_done_receipt(
                    {"status": "done"},
                    live=False,
                    ledger_path=fake_ledger,
                )
        self.assertEqual(res_pr["gate"], "pr_gate")
        self.assertEqual(res_done["gate"], "done_audit")
        self.assertIn("pr_gate", "\n".join(cm_pr.output))
        self.assertIn("done_audit", "\n".join(cm_done.output))

    def test_resolve_active_gear_safe_logs_on_expected_exception(self) -> None:
        fake_mod = mock.Mock()
        fake_mod.resolve_gear.side_effect = RuntimeError("boom")
        with mock.patch.dict(sys.modules, {"gear_shifting": fake_mod}):
            with self.assertLogs(jev_gates.logger.name, level="WARNING") as cm:
                gear = jev_gates._resolve_active_gear_safe(cfg={"a": 1})
        self.assertEqual(gear, "cruise")
        self.assertIn("RuntimeError", "\n".join(cm.output))

    def test_resolve_active_gear_safe_does_not_swallow_unexpected_exception(self) -> None:
        fake_mod = mock.Mock()
        fake_mod.resolve_gear.side_effect = ZeroDivisionError("unexpected")
        with mock.patch.dict(sys.modules, {"gear_shifting": fake_mod}):
            with self.assertRaises(ZeroDivisionError):
                jev_gates._resolve_active_gear_safe(cfg={"a": 1})


if __name__ == "__main__":
    unittest.main()
