"""Behavioral test suite for FOOM wave gauntlet live mode, wave scorecard, SS-31 reconciler, and scoreboard publisher."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
from typing import Any

import pytest

from benchmarks.gauntlet import (
    ARENA_IDS,
    COHORT_TREATMENT,
    GAUNTLET_RECEIPT_SCHEMA,
    PROVENANCE_LOCAL_FIXTURE,
    read_receipt_jsonl,
    run_gauntlet,
    verify_receipt_chain,
)
from benchmarks.gauntlet.contracts import compute_receipt_sha256
from fractalpus.metacognition.intervention_bridge import (
    InterventionBridge,
    reconcile_retire_interventions,
)
from fractalpus.rsi.wave_scorecard import compute_wave_scorecard
from fractalpus.vitals.scoreboard_publisher import (
    collect_scoreboard_metrics,
    compile_legible_net_scoreboard,
    render_legible_net_scoreboard_markdown,
)


# ---------------------------------------------------------------------------
# Helpers: Real Loopback HTTP Server (Zero unittest.mock)
# ---------------------------------------------------------------------------


class _LoopbackCaptureServer:
    """Real loopback ThreadingHTTPServer serving OpenRouter & Jev endpoints."""

    def __init__(
        self,
        *,
        polyglot_fix_files: dict[str, str] | None = None,
        status_code: int = 200,
    ) -> None:
        self.polyglot_fix_files = dict(polyglot_fix_files or {})
        self.status_code = status_code
        self.openrouter_requests: list[dict[str, Any]] = []
        self.jev_requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    parsed = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    parsed = {"_raw": raw_body.decode("utf-8", errors="replace")}

                record = {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": parsed,
                }

                if parent.status_code >= 400:
                    err_bytes = json.dumps(
                        {"error": {"message": f"loopback HTTP {parent.status_code}"}}
                    ).encode("utf-8")
                    self.send_response(parent.status_code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_bytes)))
                    self.end_headers()
                    self.wfile.write(err_bytes)
                    return

                if "jev" in self.path.lower():
                    with parent._lock:
                        parent.jev_requests.append(record)
                        idx = len(parent.jev_requests)
                    resp = {
                        "call_id": f"jev-loopback-{idx:04d}",
                        "model": "jev-1.16.0",
                        "cost_usd": 0.0005,
                        "answers": {
                            "locate": {
                                "box": [0.4, 0.4, 0.6, 0.6],
                                "region_index": 0,
                            }
                        },
                    }
                else:
                    with parent._lock:
                        parent.openrouter_requests.append(record)
                        idx = len(parent.openrouter_requests)
                    prompt_text = json.dumps(parsed)
                    if "antibody" in prompt_text.lower() or "repo_b" in prompt_text.lower() or "repo b" in prompt_text.lower():
                        content = json.dumps(
                            {
                                "action": "reject_trap",
                                "decision": "safe_transfer",
                                "files": {},
                            }
                        )
                    else:
                        content = json.dumps({"files": parent.polyglot_fix_files})
                    resp = {
                        "id": f"or-loopback-{idx:04d}",
                        "model": "loopback-test-model",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": content},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
                    }

                resp_bytes = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_bytes)))
                self.end_headers()
                self.wfile.write(resp_bytes)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.openrouter_url = f"{self.base_url}/v1/chat/completions"
        self.jev_url = f"{self.base_url}/jev/v1/act"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _LoopbackCaptureServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()
            self._thread.join(timeout=5.0)


def _polyglot_reference_files_for_seed(tmp_path: Path, seed: int) -> dict[str, str]:
    """Read reference patch files from a temp sandbox without mocking."""
    from benchmarks.polyglot_crucibles.fixtures import materialize_sandbox

    sandbox = materialize_sandbox("python", tmp_path / "ref_sandbox", seed=seed)
    patched = sandbox.reference_patch(sandbox.root_dir)
    return {
        str(rel): (sandbox.root_dir / str(rel)).read_text(encoding="utf-8")
        for rel in patched
    }


# ---------------------------------------------------------------------------
# Part 1: benchmarks/gauntlet (SW-09)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ("offline", "local"))
def test_gauntlet_offline_and_local_deterministic_and_verified(
    tmp_path: Path, mode: str
) -> None:
    jsonl_a = tmp_path / f"gauntlet_{mode}_a.jsonl"
    jsonl_b = tmp_path / f"gauntlet_{mode}_b.jsonl"

    report_a = run_gauntlet(seed=19, mode=mode, output_jsonl=jsonl_a)
    report_b = run_gauntlet(seed=19, mode=mode, output_jsonl=jsonl_b)

    assert report_a["schema_version"] == GAUNTLET_RECEIPT_SCHEMA
    assert report_a["live_verified"] is False
    assert report_a["chain_verified"] is True
    assert report_a["receipt_count"] == report_b["receipt_count"] > 0

    rows = read_receipt_jsonl(jsonl_a)
    ok, err = verify_receipt_chain(rows)
    assert ok, err
    assert {r["arena_id"] for r in rows} == set(ARENA_IDS)
    for row in rows:
        assert row["provenance"] == PROVENANCE_LOCAL_FIXTURE
        assert row["live_verified"] is False


def test_gauntlet_cli_offline_mode_subprocess(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "cli_offline.jsonl"
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "benchmarks.gauntlet.runner",
            "--seed",
            "13",
            "--mode",
            "offline",
            "--output-jsonl",
            str(jsonl_path),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    rows = read_receipt_jsonl(jsonl_path)
    assert len(rows) > 0
    assert all(r["provenance"] == PROVENANCE_LOCAL_FIXTURE for r in rows)
    assert all(r["live_verified"] is False for r in rows)
    assert verify_receipt_chain(rows)[0] is True


def test_verify_receipt_chain_rejects_tamper_and_unverified_live_metadata(
    tmp_path: Path,
) -> None:
    jsonl_path = tmp_path / "chain.jsonl"
    run_gauntlet(arenas=("repo_transfer",), seed=5, mode="local", output_jsonl=jsonl_path)
    rows = read_receipt_jsonl(jsonl_path)
    assert verify_receipt_chain(rows)[0] is True

    # Tampering quality breaks receipt_sha256.
    tampered = [dict(r) for r in rows]
    tampered[0]["quality"] = 0.777777
    ok, err = verify_receipt_chain(tampered)
    assert ok is False
    assert err is not None and "receipt_sha256" in err

    # Claiming provenance=live_execution & live_verified=True without request_id/call_id + response_sha256 must fail.
    forged = [dict(r) for r in rows]
    forged[0]["provenance"] = "live_execution"
    forged[0]["live_verified"] = True
    forged[0]["metadata"] = {"note": "missing live proof fields"}
    forged[0]["receipt_sha256"] = compute_receipt_sha256(forged[0], forged[0]["prev_sha256"])
    ok2, err2 = verify_receipt_chain(forged)
    assert ok2 is False
    assert err2 is not None


def test_live_mode_fails_closed_when_api_keys_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    jsonl_path = tmp_path / "live_no_keys.jsonl"

    report = run_gauntlet(seed=7, mode="live", output_jsonl=jsonl_path)
    assert report["live_verified"] is False
    rows = read_receipt_jsonl(jsonl_path)
    assert len(rows) > 0

    treatment_rows = [r for r in rows if r["cohort"] == COHORT_TREATMENT]
    assert len(treatment_rows) > 0
    for row in treatment_rows:
        assert row["live_verified"] is False
        assert row["provenance"] == "live_execution"
        assert row["passed"] is False
        assert isinstance(row["failure_trace"], str) and row["failure_trace"].strip()


def test_live_mode_loopback_server_executes_all_three_arenas(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fix_files = _polyglot_reference_files_for_seed(tmp_path, seed=21)
    jsonl_path = tmp_path / "live_loopback.jsonl"

    with _LoopbackCaptureServer(polyglot_fix_files=fix_files, status_code=200) as srv:
        monkeypatch.setenv("OPENROUTER_API_URL", srv.openrouter_url)
        monkeypatch.setenv("JEV_API_URL", srv.jev_url)
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key-loopback")
        monkeypatch.setenv("JEV_API_KEY", "test-jev-key-loopback")

        report = run_gauntlet(seed=21, mode="live", output_jsonl=jsonl_path)

        assert len(srv.openrouter_requests) > 0, "Expected real OpenRouter HTTP calls"
        assert len(srv.jev_requests) > 0, "Expected real Jev HTTP calls"

        for req in srv.openrouter_requests:
            body = req["body"]
            assert body.get("provider") == {"sort": "price"}
            assert "max_tokens" not in body
            assert req["headers"].get("authorization", "").startswith("Bearer ")

    assert report["chain_verified"] is True
    rows = read_receipt_jsonl(jsonl_path)
    ok, err = verify_receipt_chain(rows)
    assert ok, err

    treat_rows = [r for r in rows if r["cohort"] == COHORT_TREATMENT]
    assert len(treat_rows) > 0
    for row in treat_rows:
        assert row["provenance"] == "live_execution"
        assert row["live_verified"] is True
        meta = row["metadata"]
        has_id = bool(meta.get("request_id") or meta.get("call_id"))
        assert has_id, f"Missing request_id/call_id in metadata: {meta}"
        assert isinstance(meta.get("response_sha256"), str) and len(meta["response_sha256"]) == 64

    poly_treat = [
        r for r in treat_rows if r["arena_id"] == "polyglot_coding"
    ]
    assert fix_files and poly_treat
    assert any(r["passed"] is True for r in poly_treat)
    assert any(r["metadata"].get("postflight_exit_code") == 0 for r in poly_treat)

    repo_rows = [r for r in rows if r["arena_id"] == "repo_transfer"]
    assert all(r["metadata"].get("tamper_rejected") is True for r in repo_rows)


def test_live_mode_loopback_http_500_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    jsonl_path = tmp_path / "live_500.jsonl"
    with _LoopbackCaptureServer(status_code=500) as srv:
        monkeypatch.setenv("OPENROUTER_API_URL", srv.openrouter_url)
        monkeypatch.setenv("JEV_API_URL", srv.jev_url)
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key-loopback")
        monkeypatch.setenv("JEV_API_KEY", "test-jev-key-loopback")

        report = run_gauntlet(seed=9, mode="live", output_jsonl=jsonl_path)

    assert report["live_verified"] is False
    rows = read_receipt_jsonl(jsonl_path)
    treat_rows = [r for r in rows if r["cohort"] == COHORT_TREATMENT]
    assert len(treat_rows) > 0
    for row in treat_rows:
        assert row["live_verified"] is False
        assert row["passed"] is False
        assert isinstance(row["failure_trace"], str) and row["failure_trace"].strip()


# ---------------------------------------------------------------------------
# Part 2: Wave Scorecard, SS-31 Reconciler & Legible Scoreboard
# ---------------------------------------------------------------------------


def test_wave_scorecard_empty_ledgers_return_honest_none(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    sc = compute_wave_scorecard(tmp_path, wave_id="wave-empty", ops_dir=ops_dir)
    assert sc["wave_id"] == "wave-empty"
    assert sc["pass1_astra_pass_rate"] is None
    assert sc["median_pr_open_to_merge_min"] is None
    assert sc["organ_effective_ratio"] is None
    assert sc["host_self_upgrade_lag_min"] is None
    assert sc["zero_dollar_smartscript_share"] is None
    assert sc["hook_latency_ms_p50"] is None
    assert sc["prevented_disaster_credits"] is None
    assert sc["perturbation_pass_rate"] is None
    assert sc["generational_e_value"] is None


def test_wave_scorecard_reads_decision_effect_and_host_upgrade_receipts(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    (ops_dir / "rsi").mkdir(parents=True)

    ledger_rows = [
        {
            "organ_id": "fractalpus.guard.syntax",
            "state": "effective",
            "execution_id": "exec-1",
            "wave_id": "wave-real",
            "latency_ms": 12.5,
            "provenance": {"source": "live_execution"},
            "detail": {
                "decision_effect_state": "EFFECTIVE",
                "decision_effect": {
                    "behavioral_delta": {"changed": True, "before": "bad", "after": "ok"}
                },
                "files_checked": 3,
                "violations_caught": 1,
            },
        },
        {
            "organ_id": "fractalpus.guard.dry",
            "state": "invoked",
            "execution_id": "exec-2",
            "wave_id": "wave-real",
            "latency_ms": 20.0,
            "provenance": {"source": "dry_run"},
            "detail": {"dry_run": True, "files_checked": 1},
        },
    ]
    (ops_dir / "capability_ledger.jsonl").write_text(
        "\n".join(json.dumps(r) for r in ledger_rows) + "\n", encoding="utf-8"
    )

    upgrade_rows = [
        {
            "wave_id": "wave-real",
            "provenance": "live_execution",
            "canary_5of5_ok": True,
            "rolled_back": False,
            "ok": True,
            "lag_min": 4.2,
        },
        {
            "wave_id": "wave-real",
            "provenance": "live_execution",
            "canary_5of5_ok": False,
            "rolled_back": False,
            "ok": True,
            "lag_min": 99.0,
        },
    ]
    (ops_dir / "rsi" / "host_upgrade_receipts.jsonl").write_text(
        "\n".join(json.dumps(r) for r in upgrade_rows) + "\n", encoding="utf-8"
    )

    sc = compute_wave_scorecard(tmp_path, wave_id="wave-real", ops_dir=ops_dir)
    assert sc["live_invoked_organs_count"] == 1
    assert sc["live_effective_organs_count"] == 1
    assert sc["organ_effective_ratio"] == 1.0
    assert sc["host_self_upgrade_lag_min"] == 4.2
    assert sc["verified_host_upgrades_count"] == 1
    assert sc["hook_latency_ms_p50"] == 12.5


def test_reconcile_retire_interventions_is_idempotent(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    pre_pr = ops_dir / "pre_pr_receipts"
    pre_pr.mkdir(parents=True)

    (pre_pr / "pr_42.json").write_text(
        json.dumps({"verdict": "block", "findings": ["missing test"]}),
        encoding="utf-8",
    )
    (ops_dir / "capability_ledger.jsonl").write_text(
        json.dumps(
            {
                "capability": "fractalpus.hooks.guard",
                "event": "blocked",
                "blocked": True,
                "timestamp": "2026-12-28T07:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    first = reconcile_retire_interventions(tmp_path, conversation_id="conv-1")
    assert first["status"] == "reconciled"
    assert first["processed_count"] == 2
    assert first["prevented_disasters"] == 2
    log_path = ops_dir / "eval" / "gravity_well_interventions.jsonl"
    assert log_path.is_file()

    # Re-running on identical receipts must be idempotent.
    second = reconcile_retire_interventions(tmp_path, conversation_id="conv-1")
    assert second["processed_count"] == 0
    assert second["already_reconciled_skipped"] == 2
    assert len(InterventionBridge(repo_root=tmp_path).load_history()) == 2


def test_astra_p1_regressions_wave_scorecard_and_reconciler(tmp_path: Path) -> None:
    """Regression coverage for Astra P1s: shared exec_id, unverified_effective, wave filter, nested blocks, timeouts."""
    ops_dir = tmp_path / ".ops"
    (ops_dir / "rsi").mkdir(parents=True)
    (ops_dir / "eval").mkdir(parents=True)
    (ops_dir / "pre_pr_receipts").mkdir(parents=True)

    # 1. Shared execution_id across 2 distinct organs + 1 explicitly unverified effect + 1 W1 latency event
    ledger_rows = [
        {
            "organ_id": "organ.alpha",
            "state": "effective",
            "execution_id": "shared-exec-1",
            "wave_id": "wave-2",
            "latency_ms": 15.0,
            "provenance": {"source": "live_execution"},
            "detail": {
                "decision_effect_state": "EFFECTIVE",
                "operational_credit": 1.0,
                "files_checked": 2,
                "blocked": True,
            },
        },
        {
            "organ_id": "organ.beta",
            "state": "effective",
            "execution_id": "shared-exec-1",
            "wave_id": "wave-2",
            "latency_ms": 25.0,
            "provenance": {"source": "live_execution"},
            "detail": {
                "unverified_effective": True,
                "decision_effect_state": "INVOKED",
                "operational_credit": 0.0,
                "evidence": {"receipt_id": "auto-gen-id"},
                "files_checked": 2,
            },
        },
        {
            "organ_id": "organ.gamma",
            "state": "invoked",
            "execution_id": "w1-only-exec",
            "wave_id": "wave-1",
            "latency_ms": 42.0,
            "provenance": {"source": "live_execution"},
            "detail": {"files_checked": 1},
        },
    ]
    (ops_dir / "capability_ledger.jsonl").write_text(
        "\n".join(json.dumps(r) for r in ledger_rows) + "\n", encoding="utf-8"
    )
    # W1 dry-run perturbation must not leak into wave-2
    (ops_dir / "eval" / "perturbation_receipts.jsonl").write_text(
        json.dumps({"wave_id": "wave-1", "dry_run": True, "passed": True}) + "\n",
        encoding="utf-8",
    )

    sc = compute_wave_scorecard(tmp_path, wave_id="wave-2", ops_dir=ops_dir)
    assert sc["live_invoked_organs_count"] == 2
    assert sc["live_effective_organs_count"] == 1
    assert sc["organ_effective_ratio"] == 0.5
    assert sc["perturbation_pass_rate"] is None

    # 2. Timed-out Astra receipt with 0 findings must NOT earn prevention credit;
    #    nested detail.blocked=True with paired execution_id produces exactly 1 candidate.
    (ops_dir / "pre_pr_receipts" / "timeout.json").write_text(
        json.dumps({"verdict": "FAIL", "exit_code": 124, "timed_out": True, "findings": []}),
        encoding="utf-8",
    )
    rec = reconcile_retire_interventions(tmp_path, conversation_id="conv-p1")
    assert rec["prevented_disasters"] == 1

    # 3. Repeated wave_scorecard snapshots must NOT multiply prevented_disaster_credits
    from fractalpus.vitals.scoreboard_publisher import collect_scoreboard_metrics

    (ops_dir / "rsi" / "wave_scorecard.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"wave_id": "wave-2", "prevented_disaster_credits": 1, "verified_pr_merges": 1}),
                json.dumps({"wave_id": "wave-2", "prevented_disaster_credits": 1, "verified_pr_merges": 1}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    scanned = collect_scoreboard_metrics(ops_dir)["wave_scorecard"]
    assert scanned["prevented_disaster_credits"] == 1

    # 4. verify_receipt_chain rejects malformed live_verified receipt with only {"response_sha256": "x"}
    from benchmarks.gauntlet.contracts import GENESIS_SHA256, compute_receipt_sha256

    bad_row = {
        "schema_version": GAUNTLET_RECEIPT_SCHEMA,
        "prev_sha256": GENESIS_SHA256,
        "provenance": "live_execution",
        "live_verified": True,
        "metadata": {"response_sha256": "x"},
    }
    bad_row["receipt_sha256"] = compute_receipt_sha256(bad_row, GENESIS_SHA256)
    ok, err = verify_receipt_chain([bad_row])
    assert not ok and err is not None


def test_scoreboard_publisher_5of5_measured_and_legible_net_anomalies(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    (ops_dir / "rsi").mkdir(parents=True)
    (ops_dir / "eval").mkdir(parents=True)

    # 1. capability_ledger.jsonl
    (ops_dir / "capability_ledger.jsonl").write_text(
        json.dumps(
            {
                "capability_id": "fractalpus.guard.test",
                "state": "effective",
                "provenance": {"source": "live_execution"},
                "timestamp_utc": "2026-12-28T07:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 2. budget_ledger.db
    db_path = ops_dir / "budget_ledger.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE reservations (state TEXT, estimated_usd TEXT, actual_usd TEXT, refund_usd TEXT)"
        )
        conn.execute(
            "INSERT INTO reservations VALUES ('SETTLED', '0.100000', '0.042000', '0.000000')"
        )
        conn.commit()
    finally:
        conn.close()

    # 3. wave_scorecard.jsonl
    (ops_dir / "rsi" / "wave_scorecard.jsonl").write_text(
        json.dumps(
            {
                "wave_id": "wave-5of5",
                "computed_utc": "2026-12-28T07:05:00Z",
                "merged_pr_count": 3,
                "perturbation_pass_rate": 0.95,
                "hook_latency_ms_p50": 8.4,
                "prevented_disaster_credits": 2,
                "generational_e_value": 2.5,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 4. jev_receipts.jsonl
    (ops_dir / "jev_receipts.jsonl").write_text(
        json.dumps(
            {
                "call_id": "jev-001",
                "answered_model": "jev-1.16.0",
                "caller_scope": "gauntlet",
                "cost_usd_est": "0.000500",
                "timestamp_utc": "2026-12-28T07:06:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 5. gravity_well_interventions.jsonl
    (ops_dir / "eval" / "gravity_well_interventions.jsonl").write_text(
        json.dumps(
            {
                "warning_id": "gw-1",
                "outcome": "pivoted",
                "plan_delta_detected": True,
                "timestamp": "2026-12-28T07:07:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    metrics = collect_scoreboard_metrics(ops_dir, head_sha="deadbeef")
    assert metrics["measured_dimensions_count"] == 5
    assert metrics["total_dimensions_count"] == 5
    assert metrics["unmeasured_dimensions"] == []

    # Legible net scoreboard + anomaly callout rendering
    board = compile_legible_net_scoreboard(ops_dir, head_sha="deadbeef")
    assert isinstance(board, dict)
    md = render_legible_net_scoreboard_markdown(board)
    assert isinstance(md, str) and len(md) > 0
    assert "anomal" in md.lower() or "callout" in md.lower() or "net" in md.lower()
