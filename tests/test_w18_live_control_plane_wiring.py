"""Wave 18-B tests for live control-plane wiring in org_bus & org_bus_supervisor."""
from __future__ import annotations

import argparse
import email.message
import io
import json
import pathlib
import sys
import urllib.error
from unittest.mock import patch

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus  # noqa: E402
import org_bus_supervisor  # noqa: E402
from fractalpus.budget.ledger import InsufficientBudgetError  # noqa: E402
from fractalpus.bus_contract import OrgPhysicsContract, OrgRuntimeBounds  # noqa: E402
from fractalpus.evolve_calibration import CalibrationStore, OutcomeLabel  # noqa: E402
from fractalpus.infra.resilience import (  # noqa: E402
    CircuitOpenError,
    CircuitState,
    ErrorClass,
    classify_error,
)
from fractalpus.pivot_controller import (  # noqa: E402
    PivotController,
    PivotEventKind,
    PivotSeverity,
    PivotState,
)


def _make_http_error(
    code: int,
    body: str = "err",
    *,
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError(
        url="http://127.0.0.1:9999/ConversationService/CreateConversation",
        code=code,
        msg=f"HTTP {code}",
        hdrs=msg,
        fp=io.BytesIO(body.encode("utf-8")),
    )


@pytest.fixture(autouse=True)
def _reset_cs_circuit():
    org_bus.reset_cs_circuit_registry()
    yield
    org_bus.reset_cs_circuit_registry()


# ---------------------------------------------------------------------------
# 1. SQLite-WAL BudgetLedger
# ---------------------------------------------------------------------------


class TestBudgetLedgerWiring:
    def test_resolve_budget_ledger_path_precedence(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("FRACTALPUS_BUDGET_LEDGER_DB", raising=False)
        assert org_bus.resolve_budget_ledger_path() == pathlib.Path(".ops") / "budget_ledger.db"
        assert org_bus.resolve_budget_ledger_path(tmp_path / ".ops") == tmp_path / ".ops" / "budget_ledger.db"

        override = tmp_path / "override" / "custom.db"
        monkeypatch.setenv("FRACTALPUS_BUDGET_LEDGER_DB", str(override))
        assert org_bus.resolve_budget_ledger_path(tmp_path / ".ops") == override

    def test_reserve_commit_and_summary(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("FRACTALPUS_BUDGET_LEDGER_DB", raising=False)
        ops_dir = tmp_path / ".ops"
        ledger = org_bus.get_budget_ledger(ops_dir, default_cap_usd=10.0)
        assert ledger is not None
        try:
            _, handle = org_bus.budget_reserve_launch(
                "l1_alpha",
                scope_key="org_bus",
                estimated_usd=2.5,
                ops_runtime_dir=ops_dir,
                ledger=ledger,
            )
            assert handle is not None
            assert handle.reservation_id

            mid_summary = org_bus.get_budget_ledger_summary(ops_dir, scope_key="org_bus", ledger=ledger)
            assert mid_summary["available"] is True
            assert mid_summary["active_reserved_usd"] == pytest.approx(2.5)
            assert mid_summary["available_usd"] == pytest.approx(7.5)

            receipt = org_bus.budget_finalize_launch(ledger, handle, ok=True, actual_usd=1.75)
            assert receipt is not None
            assert receipt["action"] == "commit"
            assert receipt["reservation_id"] == handle.reservation_id
            assert receipt["actual_usd"] == pytest.approx(1.75)
            assert receipt["spent_usd_after"] == pytest.approx(1.75)

            end_summary = org_bus.get_budget_ledger_summary(ops_dir, scope_key="org_bus", ledger=ledger)
            assert end_summary["spent_usd"] == pytest.approx(1.75)
            assert end_summary["active_reserved_usd"] == pytest.approx(0.0)
            assert end_summary["available_usd"] == pytest.approx(8.25)
        finally:
            ledger.close()

    def test_reserve_rollback_releases_funds(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("FRACTALPUS_BUDGET_LEDGER_DB", raising=False)
        ops_dir = tmp_path / ".ops"
        ledger = org_bus.get_budget_ledger(ops_dir, default_cap_usd=5.0)
        assert ledger is not None
        try:
            _, handle = org_bus.budget_reserve_launch(
                "l2_beta",
                scope_key="org_bus",
                estimated_usd=3.0,
                ops_runtime_dir=ops_dir,
                ledger=ledger,
            )
            assert handle is not None

            receipt = org_bus.budget_finalize_launch(
                ledger,
                handle.reservation_id,
                ok=False,
                reason="rpc_failed",
            )
            assert receipt is not None
            assert receipt["action"] == "rollback"
            assert receipt["reservation_id"] == handle.reservation_id
            assert receipt["rolled_back"] is True

            summary = org_bus.get_budget_ledger_summary(ops_dir, scope_key="org_bus", ledger=ledger)
            assert summary["spent_usd"] == pytest.approx(0.0)
            assert summary["active_reserved_usd"] == pytest.approx(0.0)
            assert summary["available_usd"] == pytest.approx(5.0)
        finally:
            ledger.close()

    def test_insufficient_budget_raises(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("FRACTALPUS_BUDGET_LEDGER_DB", raising=False)
        ops_dir = tmp_path / ".ops"
        ledger = org_bus.get_budget_ledger(ops_dir, default_cap_usd=1.0)
        assert ledger is not None
        try:
            with pytest.raises(InsufficientBudgetError):
                org_bus.budget_reserve_launch(
                    "l1_expensive",
                    scope_key="org_bus",
                    estimated_usd=5.0,
                    ops_runtime_dir=ops_dir,
                    ledger=ledger,
                )
        finally:
            ledger.close()

    def test_cmd_metrics_and_cmd_status_control_plane_payload(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        db_path = tmp_path / "metrics_budget.db"
        monkeypatch.setenv("FRACTALPUS_BUDGET_LEDGER_DB", str(db_path))

        rc_metrics = org_bus.cmd_metrics(argparse.Namespace(scope_key="org_bus", ops_dir=str(tmp_path / ".ops")))
        assert rc_metrics == 0
        metrics_payload = json.loads(capsys.readouterr().out)
        assert "budget_ledger" in metrics_payload
        assert "circuit_breakers" in metrics_payload
        assert metrics_payload["budget_ledger"]["available"] is True
        assert metrics_payload["circuit_breakers"]["available"] is True
        assert metrics_payload["circuit_breakers"]["name"] == "conversation_service"

        manifest_path = tmp_path / "manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "conversations": [
                        {"slot": "l0_root", "conversation_id": "cid-l0", "level": "L0", "status": "RUNNING"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        rc_status = org_bus.cmd_status(
            argparse.Namespace(
                manifest=str(manifest_path),
                tree=False,
                ascii=False,
                json=False,
                summary=True,
                shifts_dir=str(tmp_path / "shifts"),
                repo_root=str(tmp_path),
                max_age_hours=24.0,
                include_retired=True,
                all=False,
            )
        )
        assert rc_status == 0
        summary_payload = json.loads(capsys.readouterr().out)
        assert "control_plane" in summary_payload
        assert summary_payload["control_plane"]["budget_ledger"]["available"] is True
        assert summary_payload["control_plane"]["circuit_breakers"]["state"] == CircuitState.CLOSED.value


# ---------------------------------------------------------------------------
# 2. 3-class CircuitRegistry around call_cs
# ---------------------------------------------------------------------------


class TestCallCsCircuitRegistry:
    def _set_cs_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:9999")
        monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "dummy-token")

    def test_parse_retry_after_header(self):
        assert org_bus._parse_retry_after_header(_make_http_error(429, headers={"Retry-After": "12"})) == pytest.approx(12.0)
        assert org_bus._parse_retry_after_header(_make_http_error(429, headers={"Retry-After": "2.5"})) == pytest.approx(2.5)
        assert org_bus._parse_retry_after_header(_make_http_error(429, headers={"Retry-After": "-1"})) is None
        assert org_bus._parse_retry_after_header(_make_http_error(429, headers={"Retry-After": "invalid"})) is None
        assert org_bus._parse_retry_after_header(_make_http_error(429)) is None

    def test_http_429_triggers_rate_limit_cooldown_not_permanent(self, monkeypatch: pytest.MonkeyPatch):
        self._set_cs_env(monkeypatch)
        err = _make_http_error(429, body="slow down", headers={"Retry-After": "30"})
        assert classify_error(err, status_code=429) == ErrorClass.RATE_LIMIT

        with patch("urllib.request.urlopen", side_effect=err):
            with pytest.raises(RuntimeError) as exc_info:
                org_bus.call_cs("CreateConversation", {"x": 1})
        assert str(exc_info.value) == "ConversationService/CreateConversation HTTP 429: slow down"

        snap = org_bus.get_cs_circuit_summary()
        assert snap["permanently_failed"] is False
        key_state = snap["key_states"]["CreateConversation"]
        assert key_state["cooldown_remaining_s"] > 0.0
        assert key_state["permanently_failed"] is False

        # Subsequent call while cooldown active raises CircuitOpenError with permanently_failed == False
        with patch("urllib.request.urlopen", side_effect=AssertionError("should not invoke urlopen")):
            with pytest.raises(CircuitOpenError) as open_exc:
                org_bus.call_cs("CreateConversation", {"x": 1})
        assert open_exc.value.permanently_failed is False
        assert open_exc.value.retry_after_s > 0.0

    @pytest.mark.parametrize("status_code,body", [(401, "unauthorized"), (403, "forbidden")])
    def test_http_401_403_classified_permanent_and_preserves_message(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status_code: int,
        body: str,
    ):
        self._set_cs_env(monkeypatch)
        err = _make_http_error(status_code, body=body)
        assert classify_error(err, status_code=status_code) == ErrorClass.PERMANENT

        with patch("urllib.request.urlopen", side_effect=err):
            with pytest.raises(RuntimeError) as exc_info:
                org_bus.call_cs("CreateConversation", {"x": 1})
        assert str(exc_info.value) == f"ConversationService/CreateConversation HTTP {status_code}: {body}"

        snap = org_bus.get_cs_circuit_summary()
        assert snap["key_states"].get("CreateConversation") is not None

        # Key is quarantined permanently until reset
        with pytest.raises(CircuitOpenError) as open_exc:
            org_bus.call_cs("CreateConversation", {"x": 1})
        assert open_exc.value.permanently_failed is True

    def test_http_503_and_timeout_classified_transient_and_opens_circuit(self, monkeypatch: pytest.MonkeyPatch):
        self._set_cs_env(monkeypatch)
        err_503 = _make_http_error(503, body="unavailable")
        assert classify_error(err_503, status_code=503) == ErrorClass.TRANSIENT

        # failure_threshold is 5; mix 503 and TimeoutError
        for i in range(4):
            err = _make_http_error(503, body=f"unavailable-{i}")
            with patch("urllib.request.urlopen", side_effect=err):
                with pytest.raises(RuntimeError) as exc_info:
                    org_bus.call_cs("SendMessage", {"i": i})
            assert str(exc_info.value) == f"ConversationService/SendMessage HTTP 503: unavailable-{i}"

        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with pytest.raises(TimeoutError):
                org_bus.call_cs("SendMessage", {"i": 4})

        snap = org_bus.get_cs_circuit_summary()
        assert snap["permanently_failed"] is False
        assert snap["state"] == CircuitState.OPEN.value

        with pytest.raises(CircuitOpenError) as open_exc:
            org_bus.call_cs("SendMessage", {"i": 5})
        assert open_exc.value.permanently_failed is False

        org_bus.reset_cs_circuit_registry()
        assert org_bus.get_cs_circuit_summary()["state"] == CircuitState.CLOSED.value


# ---------------------------------------------------------------------------
# 3. O(1) emit_shift_memory_rollup & BlindExcerpt
# ---------------------------------------------------------------------------


class TestMemoryRollupAndBlindExcerpt:
    def test_sanitize_rollup_scope_id(self):
        assert org_bus._sanitize_rollup_scope_id("shift/22:alpha") == "shift_22_alpha"
        assert org_bus._sanitize_rollup_scope_id("..//..") == "shift"
        assert org_bus._sanitize_rollup_scope_id("   ") == "shift"
        assert org_bus._sanitize_rollup_scope_id("a..b") == "a_b"

    def test_incremental_rollup_across_three_shifts_and_recall(self, tmp_path: pathlib.Path):
        base_dir = tmp_path / "memory_rollups"
        scope = "shift-series"
        offsets: list[int] = []
        for idx in range(1, 4):
            res = org_bus.emit_shift_memory_rollup(
                scope,
                {
                    "summary": f"Shift {idx} completed control plane wiring task{idx}",
                    "tags": ["w18", f"shift{idx}"],
                },
                base_dir=base_dir,
            )
            assert res["available"] is True
            assert res["new_records"] == 1
            assert res["bytes_read"] > 0
            assert res["rollup_bytes"] > 0
            offsets.append(res["byte_offset"])

        # Cursor byte_offset strictly advances across incremental shifts
        assert offsets[0] < offsets[1] < offsets[2]

        recalled = org_bus.recall_shift_memory(scope, "control plane task2", max_chars=700, limit=5, base_dir=base_dir)
        assert isinstance(recalled, list)
        assert len(recalled) >= 1
        assert sum(len(json.dumps(item)) for item in recalled) <= 1200

    def test_export_blind_excerpt_packet_redacts_secrets_and_paths(self, tmp_path: pathlib.Path):
        queue_path = tmp_path / "blind_queue.json"
        fake_sk = "sk" + "-" + "1234567890abcdef"
        fake_ghp = "ghp" + "_" + "ABCDEFGHIJKLMNOP1234"
        fake_win_path = "C:\\" + "Users" + "\\alice"
        fake_nix_path = "/" + "home" + "/alice"
        raw = (
            f"Error using api_key={fake_sk} and token={fake_ghp} "
            f"for user alice@example.com at {fake_win_path}\\secret\\repo\\file.py and {fake_nix_path}/work/x.py"
        )
        entry = org_bus.export_blind_excerpt_packet(
            raw,
            queue_path=queue_path,
            review_id="rev-w18",
            ttl_seconds=600,
            max_chars=2000,
            metadata={"note": "contact bob@example.com"},
        )
        assert entry["review_id"] == "rev-w18"
        redacted = entry["excerpt"]
        assert fake_sk not in redacted
        assert fake_ghp not in redacted
        assert "alice@example.com" not in redacted
        assert fake_win_path not in redacted
        assert fake_nix_path not in redacted
        assert "[REDACTED_SECRET]" in redacted
        assert "[REDACTED_PATH]" in redacted
        assert "bob@example.com" not in entry["metadata"]["note"]

    def test_cmd_blind_excerpt_cli(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]):
        queue_path = tmp_path / "cli_queue.json"
        src_file = tmp_path / "excerpt.txt"
        fake_mac_path = "/" + "Users" + "/dev"
        src_file.write_text(f"Bearer supersecrettoken12345 at {fake_mac_path}/project/a.py", encoding="utf-8")

        rc = org_bus.cmd_blind_excerpt(
            argparse.Namespace(
                text="",
                file=str(src_file),
                queue_path=str(queue_path),
                review_id="cli-rev-1",
                ttl_seconds=300,
                max_chars=500,
            )
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["review_id"] == "cli-rev-1"
        assert "supersecrettoken12345" not in payload["excerpt"]
        assert fake_mac_path not in payload["excerpt"]
        assert queue_path.is_file()


# ---------------------------------------------------------------------------
# 4. validate_supervisor_contract & has_active_descendants
# ---------------------------------------------------------------------------


class TestSupervisorContractAndDescendants:
    def test_validate_supervisor_contract_valid_tiers_l0_to_l3(self):
        entries = [
            {"slot": "s0", "level": "L0", "depth": 0},
            {"slot": "s1", "level": "L1", "depth": 1},
            {"slot": "s2", "pcp_level": "L2", "depth": 2},
            {"slot": "s3", "pcp_level": "L3", "depth": 3},
        ]
        result = org_bus_supervisor.validate_supervisor_contract(entries)
        assert result["valid"] is True
        assert result["entry_count"] == 4
        assert result["max_depth"] == 3

    def test_validate_supervisor_contract_rejects_l4(self):
        with pytest.raises(ValueError, match="invalid tier"):
            org_bus_supervisor.validate_supervisor_contract([{"slot": "bad", "level": "L4"}])

    def test_validate_supervisor_contract_rejects_excess_inflight(self):
        bounds = OrgRuntimeBounds(max_inflight_tasks=2)
        entries = [{"slot": f"s{i}", "level": "L2"} for i in range(3)]
        with pytest.raises(ValueError, match="max_inflight_tasks"):
            org_bus_supervisor.validate_supervisor_contract(entries, bounds=bounds)

    def test_validate_supervisor_contract_rejects_depth_gt_3(self):
        with pytest.raises(ValueError):
            org_bus_supervisor.validate_supervisor_contract([{"slot": "deep", "level": "L3", "depth": 4}])

    def test_validate_supervisor_contract_strict_layout(self, tmp_path: pathlib.Path):
        with pytest.raises(ValueError, match="missing required directories"):
            org_bus_supervisor.validate_supervisor_contract(
                [{"slot": "s0", "level": "L0"}],
                repo_root=tmp_path,
                strict_layout=True,
            )

        for req_dir in OrgPhysicsContract().required_layout:
            (tmp_path / req_dir).mkdir(parents=True, exist_ok=True)
        res = org_bus_supervisor.validate_supervisor_contract(
            [{"slot": "s0", "level": "L0"}],
            repo_root=tmp_path,
            strict_layout=True,
        )
        assert res["valid"] is True

    def test_has_active_descendants_caps_at_max_depth_3(self, tmp_path: pathlib.Path):
        shifts_dir = tmp_path / "shifts"
        shifts_dir.mkdir()
        tree = {
            "cid-0": ["cid-1"],
            "cid-1": ["cid-2"],
            "cid-2": ["cid-3"],
            "cid-3": ["cid-4"],  # beyond max_depth=3
        }
        desc = org_bus_supervisor.has_active_descendants(
            "cid-0",
            shifts_dir,
            active_children_fn=lambda cid, _sd: list(tree.get(cid, [])),
            max_depth=3,
        )
        assert desc == ["cid-1", "cid-2", "cid-3"]
        assert "cid-4" not in desc

        # Even if caller passes max_depth=10, contract caps effective depth at 3
        desc_capped = org_bus_supervisor.has_active_descendants(
            "cid-0",
            shifts_dir,
            active_children_fn=lambda cid, _sd: list(tree.get(cid, [])),
            max_depth=10,
        )
        assert desc_capped == ["cid-1", "cid-2", "cid-3"]


# ---------------------------------------------------------------------------
# 5. Typed PivotController
# ---------------------------------------------------------------------------


class TestTypedPivotController:
    @pytest.mark.parametrize(
        "event_type,expected_kind,expected_sev",
        [
            (org_bus_supervisor.EVENT_BLAST_QUARANTINE, PivotEventKind.SAFETY_VIOLATION, PivotSeverity.CRITICAL),
            (org_bus_supervisor.EVENT_LOOP_SIGNATURE, PivotEventKind.ASSUMPTION_FALSIFIED, PivotSeverity.HIGH),
            (org_bus_supervisor.EVENT_STALL_IDLE, PivotEventKind.DEPENDENCY_BLOCKED, PivotSeverity.MEDIUM),
            ("IDLE_NO_DONE", PivotEventKind.DEPENDENCY_BLOCKED, PivotSeverity.MEDIUM),
            ("CONTRACT_BREACH", PivotEventKind.CONTRACT_BREACH, PivotSeverity.HIGH),
            ("EXTERNAL_DIRECTIVE", PivotEventKind.EXTERNAL_DIRECTIVE, PivotSeverity.MEDIUM),
        ],
    )
    def test_build_typed_pivot_event_exact_dispatch(self, event_type, expected_kind, expected_sev):
        evt = org_bus_supervisor.build_typed_pivot_event(
            event_type,
            source_id="slot:cid",
            evidence={"event": event_type},
            reason="unit-test",
        )
        assert evt.kind == expected_kind
        assert evt.severity == expected_sev
        assert len(evt.evidence_hash) == 64

    def test_build_typed_pivot_event_rejects_unknown(self):
        with pytest.raises(ValueError, match="Unknown pivot event_type"):
            org_bus_supervisor.build_typed_pivot_event("NOT_A_REAL_EVENT", source_id="slot:cid")

    def test_route_supervisor_pivot_commits_and_never_overwrites(self):
        ctrl = PivotController(bounds=OrgRuntimeBounds(max_replan_passes=3))
        assert ctrl.state == PivotState.RUNNING

        evt1 = org_bus_supervisor.build_typed_pivot_event(
            org_bus_supervisor.EVENT_LOOP_SIGNATURE,
            source_id="l2_a:cid1",
            evidence={"count": 5},
        )
        decision1 = org_bus_supervisor.route_supervisor_pivot(
            ctrl,
            evt1,
            restart_fn=lambda: (True, "plan-1", ("restart:l2_a", "track:cid2")),
        )
        assert ctrl.state == PivotState.COMMITTED
        assert decision1.state == PivotState.COMMITTED
        assert decision1.plan is not None
        assert decision1.plan.plan_id == "plan-1"
        assert decision1.used_baseline is False

        # Attempt second pivot; COMMITTED plan must never be overwritten
        evt2 = org_bus_supervisor.build_typed_pivot_event(
            org_bus_supervisor.EVENT_BLAST_QUARANTINE,
            source_id="l2_a:cid2",
            evidence={"blast": True},
        )
        called = False

        def _should_not_run():
            nonlocal called
            called = True
            return (True, "plan-2", ("overwrite",))

        decision2 = org_bus_supervisor.route_supervisor_pivot(ctrl, evt2, restart_fn=_should_not_run)
        assert called is False
        assert ctrl.state == PivotState.COMMITTED
        assert decision2.plan is not None
        assert decision2.plan.plan_id == "plan-1"

    def test_route_supervisor_pivot_escalates_and_never_overwrites(self):
        ctrl = PivotController(bounds=OrgRuntimeBounds(max_replan_passes=3))
        evt1 = org_bus_supervisor.build_typed_pivot_event(
            "CONTRACT_BREACH",
            source_id="l2_b:cid1",
        )
        dec1 = org_bus_supervisor.route_supervisor_pivot(
            ctrl,
            evt1,
            restart_fn=lambda: (False, "fail-1", ()),
        )
        assert ctrl.state == PivotState.ESCALATED
        assert dec1.state == PivotState.ESCALATED
        orig_reason = dec1.escalation_reason
        assert orig_reason is not None and "restart_failed" in orig_reason

        evt2 = org_bus_supervisor.build_typed_pivot_event(
            org_bus_supervisor.EVENT_LOOP_SIGNATURE,
            source_id="l2_b:cid1",
        )
        dec2 = org_bus_supervisor.route_supervisor_pivot(
            ctrl,
            evt2,
            restart_fn=lambda: (True, "plan-after-escalate", ("nope",)),
        )
        assert ctrl.state == PivotState.ESCALATED
        assert dec2.state == PivotState.ESCALATED
        assert dec2.plan is None
        assert dec2.escalation_reason == orig_reason


# ---------------------------------------------------------------------------
# 6. record_supervisor_outcome -> CalibrationStore
# ---------------------------------------------------------------------------


class TestCalibrationOutcomeWiring:
    def test_record_supervisor_outcome_noop_when_store_none(self):
        res = org_bus_supervisor.record_supervisor_outcome(
            None,
            evaluator_id="org_bus_supervisor:s1",
            raw_output="DONE",
            confidence=1.0,
            outcome=OutcomeLabel.TP,
        )
        assert res is None

    def test_record_supervisor_outcome_persists_jsonl_and_computes_threshold(self, tmp_path: pathlib.Path):
        jsonl_path = tmp_path / "calibration.jsonl"
        store = CalibrationStore(jsonl_path, min_samples=4)

        samples = [
            (0.95, OutcomeLabel.TP),
            (0.85, OutcomeLabel.TP),
            (0.30, OutcomeLabel.TN),
            (0.20, OutcomeLabel.FP),
        ]
        for conf, label in samples:
            rec = org_bus_supervisor.record_supervisor_outcome(
                store,
                evaluator_id="org_bus_supervisor:lane_a",
                raw_output=label.value,
                confidence=conf,
                outcome=label,
                metadata={"wave": "w18b"},
            )
            assert rec is not None

        assert jsonl_path.is_file()
        lines = [ln for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(lines) == 4
        loaded = store.load_records()
        assert len(loaded) == 4

        result = store.compute_threshold(evaluator_id="org_bus_supervisor:lane_a")
        assert result.updated is True
        assert result.sample_count == 4
        assert 0.0 <= result.threshold <= 1.0


# ---------------------------------------------------------------------------
# 7. Pass-1 Astra Audit Regression Tests (P1 #1..#7, P2 #8)
# ---------------------------------------------------------------------------


class TestPass1AstraRegressions:
    def test_p1_1_cmd_retire_settles_and_rolls_back_open_lease(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        ops_dir = tmp_path / ".ops"
        db_path = ops_dir / "budget_ledger.db"
        monkeypatch.setenv("FRACTALPUS_BUDGET_LEDGER_DB", str(db_path))

        ledger = org_bus.get_budget_ledger(ops_dir, default_cap_usd=10.0)
        assert ledger is not None
        try:
            _, h_commit = org_bus.budget_reserve_launch("lane_commit", estimated_usd=2.0, ledger=ledger)
            _, h_rollback = org_bus.budget_reserve_launch("lane_rollback", estimated_usd=3.0, ledger=ledger)
            assert h_commit is not None and h_rollback is not None
        finally:
            ledger.close()

        fake_retire_res = {"conversation_id": "cid-1", "descendant_errors": []}
        with patch.object(org_bus, "retire_conversation_tree", return_value=fake_retire_res):
            rc_commit = org_bus.cmd_retire(
                argparse.Namespace(
                    conversation_id="cid-1",
                    archive=True,
                    recursive=True,
                    prefix="[SHIFT-ENDED]",
                    shifts_dir="",
                    repo_root=str(tmp_path),
                    manifest="",
                    ops_dir=str(ops_dir),
                    budget_reservation_id=h_commit.reservation_id,
                    actual_usd=0.90,
                    rollback_budget=False,
                )
            )
            assert rc_commit == 0

            rc_rb = org_bus.cmd_retire(
                argparse.Namespace(
                    conversation_id="cid-2",
                    archive=True,
                    recursive=True,
                    prefix="[SHIFT-ENDED]",
                    shifts_dir="",
                    repo_root=str(tmp_path),
                    manifest="",
                    ops_dir=str(ops_dir),
                    budget_reservation_id=h_rollback.reservation_id,
                    actual_usd=None,
                    rollback_budget=True,
                )
            )
            assert rc_rb == 0

        ledger_check = org_bus.get_budget_ledger(ops_dir, default_cap_usd=10.0)
        assert ledger_check is not None
        try:
            summary = org_bus.get_budget_ledger_summary(ops_dir, ledger=ledger_check)
        finally:
            ledger_check.close()
        assert summary["spent_usd"] == pytest.approx(0.90)
        assert summary["active_reserved_usd"] == pytest.approx(0.0)
        assert summary["available_usd"] == pytest.approx(9.10)

    def test_p1_2_post_create_pin_failure_preserves_cid_and_quarantines_lease(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        ops_dir = tmp_path / ".ops"
        db_path = ops_dir / "budget_ledger.db"
        monkeypatch.setenv("FRACTALPUS_BUDGET_LEDGER_DB", str(db_path))

        # Verify create_full_conversation attaches conversation_id when pinning fails
        def _fake_call_cs(method: str, payload: dict, **kwargs):
            if method == "CreateConversation":
                return {"conversation": {"id": "cid-pin-fail", "model": "gemini-helium-low"}}
            if method == "UpdateConversation":
                raise RuntimeError("pin RPC failed")
            return {}

        with patch.object(org_bus, "call_cs", side_effect=_fake_call_cs), patch.object(
            org_bus, "_verify_returned_model"
        ):
            with pytest.raises(RuntimeError, match="pin RPC failed") as exc_info:
                org_bus.create_full_conversation(
                    project_id="proj-1",
                    title="T",
                    model="gemini-helium-low",
                    tags=[],
                    prompt_text="hi",
                    level="L1",
                    auto_pin=True,
                )
        assert getattr(exc_info.value, "conversation_id", "") == "cid-pin-fail"

        # Verify cmd_launch_one quarantines failed_post_create with CID and budget_reservation_id
        # without rolling back the reservation lease.
        reg_path = tmp_path / "registry.json"
        reg_path.write_text(json.dumps({"project_id": "proj-1", "conversations": []}), encoding="utf-8")
        brief_path = tmp_path / "brief.md"
        brief_path.write_text("do work", encoding="utf-8")

        args = argparse.Namespace(
            project_id="proj-1",
            slot="l2_pin_fail",
            title="Pin Fail Test",
            model="gemini-helium-low",
            role="builder",
            level="L2",
            auto_role_layer=False,
            sniper=False,
            allow_l0_model=False,
            brief_file=str(brief_path),
            repo_root=str(tmp_path),
            output_dir=str(tmp_path / "out"),
            registry_json=str(reg_path),
            parent_cid="cid-parent",
            ticket_issue="",
            parent_issue="",
            epic="",
            issue="",
            no_gh_issue=True,
            allow_peer_takeover=False,
            force_relaunch=False,
            allow_glob_overlap=False,
            dry_run=False,
            owned_glob=[],
            tags="",
            shifts_dir=str(tmp_path / "shifts"),
        )
        with patch.object(org_bus, "call_cs", side_effect=_fake_call_cs), patch.object(
            org_bus, "_verify_returned_model"
        ), patch.object(org_bus, "resolve_project_id", return_value="proj-1"), patch.object(
            org_bus, "validate_child_model"
        ):
            with pytest.raises(RuntimeError, match="pin RPC failed"):
                org_bus.cmd_launch_one(args)

        reg_data = json.loads(reg_path.read_text(encoding="utf-8"))
        assert len(reg_data["conversations"]) == 1
        rec = reg_data["conversations"][0]
        assert rec["status"] == "failed_post_create"
        assert rec["conversation_id"] == "cid-pin-fail"
        assert rec.get("budget_reservation_id")

        # Budget lease must remain reserved (not rolled back) because a live conversation exists
        summary = org_bus.get_budget_ledger_summary(ops_dir)
        assert summary["active_reserved_usd"] > 0.0
        assert summary["spent_usd"] == pytest.approx(0.0)

    def test_p1_3_cmd_launch_reserves_per_dispatch_and_blocks_on_insufficient_budget(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        db_path = ops_dir / "budget_ledger.db"
        monkeypatch.setenv("FRACTALPUS_BUDGET_LEDGER_DB", str(db_path))

        brief_path = tmp_path / "brief.md"
        brief_path.write_text("do work", encoding="utf-8")
        spec_path = tmp_path / "manifest.json"
        spec_path.write_text(
            json.dumps(
                {
                    "project_id": "proj-1",
                    "cwd": str(tmp_path),
                    "no_gh_issue": True,
                    "conversations": [
                        {
                            "slot": "l2_a",
                            "title": "Lane A",
                            "model": "gemini-helium-low",
                            "level": "L2",
                            "role": "builder",
                            "brief_file": str(brief_path),
                            "output_dir": str(tmp_path / "out_a"),
                        },
                        {
                            "slot": "l2_b",
                            "title": "Lane B",
                            "model": "gemini-helium-low",
                            "level": "L2",
                            "role": "builder",
                            "brief_file": str(brief_path),
                            "output_dir": str(tmp_path / "out_b"),
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        call_order: list[tuple[str, str]] = []

        def _fake_reserve(agent_id: str, **kwargs):
            call_order.append(("reserve", agent_id))
            if agent_id == "l2_b":
                raise InsufficientBudgetError("over cap")
            return None, argparse.Namespace(reservation_id=f"res-{agent_id}", estimated_usd=0.05)

        def _fake_create(**kwargs):
            call_order.append(("create", kwargs["title"]))
            return {"id": f"cid-{kwargs['title']}"}, kwargs["model"]

        launch_args = argparse.Namespace(
            manifest=str(spec_path),
            repo_root=str(tmp_path),
            slot="",
            project_id="proj-1",
            allow_glob_overlap=False,
            force_relaunch=False,
            strict_topology=False,
            allow_l0_model=False,
            parent_cid="cid-parent",
            no_gh_issue=True,
            allow_peer_takeover=False,
            shifts_dir=str(tmp_path / "shifts"),
        )
        with patch.object(org_bus, "budget_reserve_launch", side_effect=_fake_reserve), patch.object(
            org_bus, "create_full_conversation", side_effect=_fake_create
        ), patch.object(org_bus, "resolve_project_id", return_value="proj-1"), patch.object(
            org_bus, "validate_child_model"
        ):
            with pytest.raises(InsufficientBudgetError, match="over cap"):
                org_bus.cmd_launch(launch_args)

        assert ("reserve", "l2_a") in call_order
        assert ("reserve", "l2_b") in call_order
        assert ("create", "Lane B") not in call_order

    def test_p1_4_expected_404s_do_not_trip_shared_circuit(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:9999")
        monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "dummy-token")

        for i in range(5):
            err_404 = _make_http_error(404, body=f"not found {i}")
            with patch("urllib.request.urlopen", side_effect=err_404):
                with pytest.raises(RuntimeError) as exc_info:
                    org_bus.call_cs("SendMessage", {"i": i})
            assert str(exc_info.value) == f"ConversationService/SendMessage HTTP 404: not found {i}"

        snap = org_bus.get_cs_circuit_summary()
        assert snap["state"] == CircuitState.CLOSED.value
        assert snap["consecutive_failures"] == 0
        assert snap["permanently_failed"] is False

        # Subsequent GetConversation call still succeeds through the open/healthy circuit
        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"id":"cid-ok"}'

        with patch("urllib.request.urlopen", return_value=_FakeResp()):
            res = org_bus.call_cs("GetConversation", {"id": "cid-ok"})
        assert res == {"id": "cid-ok"}

    def test_p1_5_strict_layout_fails_closed_without_repo_root(self):
        with pytest.raises(ValueError, match="repo_root"):
            org_bus_supervisor.validate_supervisor_contract(
                [{"slot": "s0", "level": "L0"}],
                strict_layout=True,
                repo_root=None,
            )

    def test_p1_6_cmd_watch_allocates_fresh_controller_for_replacement_worker(self, tmp_path: pathlib.Path):
        manifest_path = tmp_path / "manifest.json"
        done_path = tmp_path / "done.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "conversations": [
                        {
                            "slot": "w1",
                            "conversation_id": "cid-1",
                            "level": "L2",
                            "done_sentinel": str(done_path),
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        controllers: dict[str, PivotController] = {}
        restarts: list[str] = []

        def _fake_restart(entry: dict, reason: str) -> str:
            new_cid = f"cid-{len(restarts) + 2}"
            restarts.append(new_cid)
            entry["conversation_id"] = new_cid
            return new_cid

        parser = argparse.ArgumentParser()
        org_bus_supervisor.add_watch_cli_args(parser)
        args = parser.parse_args(
            [
                "--manifest",
                str(manifest_path),
                "--wake-mode",
                "all",
                "--interval",
                "0.01",
                "--max-wait",
                "20.0",
                "--swarm-idle-grace",
                "0.0",
                "--max-restarts",
                "2",
            ]
        )

        def _fake_done(_dp, expected_cid="", expected_slot="") -> tuple[bool, str]:
            # Succeed only after the 2nd restart produces cid-3
            return (expected_cid == "cid-3", "ok" if expected_cid == "cid-3" else "missing")

        tick = {"t": 0.0}
        seen_by_cid: dict[str, int] = {}

        def _fake_state(cid: str) -> str:
            seen_by_cid[cid] = seen_by_cid.get(cid, 0) + 1
            return "RUNNING" if seen_by_cid[cid] == 1 else "IDLE"

        def _mono() -> float:
            tick["t"] += 0.5
            return tick["t"]

        rc = org_bus_supervisor.cmd_watch(
            args,
            get_conv_state_fn=_fake_state,
            has_recent_activity_fn=lambda *_a, **_kw: False,
            active_children_fn=lambda *_a, **_kw: [],
            check_done_fn=_fake_done,
            sleep_fn=lambda _s: None,
            monotonic_fn=_mono,
            restart_fn=_fake_restart,
            pivot_controllers=controllers,
        )
        assert rc == 0
        assert restarts == ["cid-2", "cid-3"]
        assert "w1:cid-1" in controllers and controllers["w1:cid-1"].state == PivotState.COMMITTED
        assert "w1:cid-2" in controllers and controllers["w1:cid-2"].state == PivotState.COMMITTED
        assert "w1:cid-3" in controllers and controllers["w1:cid-3"].state == PivotState.RUNNING

    def test_p1_7_concurrent_route_supervisor_pivot_invokes_restart_once(self):
        import threading

        ctrl = PivotController(bounds=OrgRuntimeBounds(max_replan_passes=3))
        barrier = threading.Barrier(2)
        lock = threading.Lock()
        invoke_count = 0

        def _slow_restart():
            nonlocal invoke_count
            with lock:
                invoke_count += 1
            import time

            time.sleep(0.05)
            return (True, "plan-once", ("restart:once",))

        def _worker(tag: str):
            evt = org_bus_supervisor.build_typed_pivot_event(
                org_bus_supervisor.EVENT_LOOP_SIGNATURE,
                source_id=f"slot:{tag}",
            )
            barrier.wait()
            return org_bus_supervisor.route_supervisor_pivot(ctrl, evt, restart_fn=_slow_restart)

        results: list = []
        t1 = threading.Thread(target=lambda: results.append(_worker("t1")))
        t2 = threading.Thread(target=lambda: results.append(_worker("t2")))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert invoke_count == 1
        assert len(results) == 2
        assert all(r.state == PivotState.COMMITTED and r.plan is not None and r.plan.plan_id == "plan-once" for r in results)

    def test_p2_8_watch_cli_adaptive_max_inflight_tasks_allows_40_entries(self, tmp_path: pathlib.Path):
        manifest_path = tmp_path / "manifest_40.json"
        convs = [
            {
                "slot": f"s{i}",
                "conversation_id": f"cid-{i}",
                "level": "L2",
                "done_sentinel": str(tmp_path / f"done_{i}.json"),
            }
            for i in range(40)
        ]
        manifest_path.write_text(json.dumps({"conversations": convs}), encoding="utf-8")

        parser = argparse.ArgumentParser()
        org_bus_supervisor.add_watch_cli_args(parser)
        args = parser.parse_args(
            [
                "--manifest",
                str(manifest_path),
                "--wake-mode",
                "all",
                "--interval",
                "0.01",
                "--max-wait",
                "1.0",
            ]
        )
        assert args.max_inflight_tasks is None

        rc = org_bus_supervisor.cmd_watch(
            args,
            get_conv_state_fn=lambda _cid: "RUNNING",
            check_done_fn=lambda *_a, **_kw: (True, "ok"),
            sleep_fn=lambda _s: None,
        )
        assert rc == 0
