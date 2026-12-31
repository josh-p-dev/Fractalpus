"""Real behavioral fail-closed edge tests for supervisor RPC verifier and CI/release watcher."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.supervisor.autopilot_rpc_verifier import (
    diff_health_transition,
    probe_autopilot_rpc_health,
)
from fractalpus.supervisor.event_ci_release_watcher import (
    ZONE_GREEN,
    ZONE_RED,
    classify_shift_zone,
    compute_backoff_delay,
    empty_watcher_state,
    poll_conditional_endpoint,
    record_etag_poll_result,
)


class TestAutopilotRpcVerifierEdges:
    """Fail-closed edge tests for autopilot_rpc_verifier."""

    @pytest.mark.parametrize(
        "bad_timeout",
        [True, False, 0, 0.0, -5.0, float("nan"), float("inf"), float("-inf"), "10", None],
    )
    def test_probe_rejects_invalid_timeout(self, tmp_path: Path, bad_timeout: Any) -> None:
        res = probe_autopilot_rpc_health(tmp_path, timeout_s=bad_timeout)
        assert res["ok"] is False
        assert res["status"] == "unhealthy"
        assert res["exit_code"] == 1
        assert "rpc_probe_invalid_timeout" in res["issues"]

    @pytest.mark.parametrize("bad_ec", [True, False, "0", 1.5, float("nan"), []])
    def test_probe_mapping_rejects_invalid_exit_code(self, tmp_path: Path, bad_ec: Any) -> None:
        res = probe_autopilot_rpc_health(
            tmp_path,
            probe_fn=lambda _root: {"ok": True, "status": "healthy", "exit_code": bad_ec},
        )
        assert res["ok"] is False
        assert res["status"] == "unhealthy"
        assert res["exit_code"] == 1
        assert "rpc_probe_invalid_exit_code" in res["issues"]

    @pytest.mark.parametrize("bad_status", ["bogus", "ok", "error", "RUNNING"])
    def test_probe_mapping_rejects_invalid_status(self, tmp_path: Path, bad_status: str) -> None:
        res = probe_autopilot_rpc_health(
            tmp_path,
            probe_fn=lambda _root: {"ok": True, "status": bad_status, "exit_code": 0},
        )
        assert res["ok"] is False
        assert res["status"] == "unhealthy"
        assert res["exit_code"] == 1
        assert "rpc_probe_invalid_status" in res["issues"]

    @pytest.mark.parametrize("bad_ec", [True, False, "0", 0.0, float("nan"), None])
    def test_probe_tuple_rejects_invalid_exit_code(self, tmp_path: Path, bad_ec: Any) -> None:
        res = probe_autopilot_rpc_health(
            tmp_path,
            probe_fn=lambda _root: (bad_ec, "out", "err"),
        )
        assert res["ok"] is False
        assert res["status"] == "unhealthy"
        assert res["exit_code"] == 1
        assert "rpc_probe_invalid_exit_code" in res["issues"]

    @pytest.mark.parametrize("bad_payload", [None, "", "healthy", 123, [0], object()])
    def test_probe_rejects_non_contract_payload_types(
        self, tmp_path: Path, bad_payload: Any
    ) -> None:
        res = probe_autopilot_rpc_health(tmp_path, probe_fn=lambda _root: bad_payload)
        assert res["ok"] is False
        assert res["status"] == "unhealthy"
        assert res["exit_code"] == 1
        assert "rpc_probe_invalid_payload" in res["issues"]

    def test_probe_accepts_valid_mapping_and_tuple(self, tmp_path: Path) -> None:
        res_map = probe_autopilot_rpc_health(
            tmp_path,
            probe_fn=lambda _root: {"ok": True, "status": "healthy", "exit_code": 0},
        )
        assert res_map["ok"] is True
        assert res_map["status"] == "healthy"
        assert res_map["exit_code"] == 0

        res_tup = probe_autopilot_rpc_health(
            tmp_path,
            probe_fn=lambda _root: (0, "ok", ""),
        )
        assert res_tup["ok"] is True
        assert res_tup["status"] == "healthy"
        assert res_tup["exit_code"] == 0

    @pytest.mark.parametrize("bad_ec", [True, False, "0", 0.0, float("nan")])
    def test_diff_health_transition_invalid_exit_code_fails_closed(self, bad_ec: Any) -> None:
        diff = diff_health_transition(
            "healthy",
            {"status": "healthy", "exit_code": bad_ec},
            now_utc="2026-01-01T00:00:00Z",
        )
        assert diff["exit_code"] == 1


class TestEventCiReleaseWatcherEdges:
    """Fail-closed edge tests for event_ci_release_watcher."""

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"base_seconds": float("nan")},
            {"base_seconds": float("inf")},
            {"base_seconds": True},
            {"ceiling_seconds": float("nan")},
            {"ceiling_seconds": float("inf")},
            {"ceiling_seconds": False},
            {"jitter_ratio": float("nan")},
            {"jitter_ratio": float("inf")},
            {"jitter_ratio": True},
        ],
    )
    def test_compute_backoff_delay_non_finite_or_bool_returns_finite(
        self, kwargs: dict[str, Any]
    ) -> None:
        delay = compute_backoff_delay(unchanged_streak=2, **kwargs)
        assert math.isfinite(delay)
        assert delay >= 0.0

    @pytest.mark.parametrize("bad_base", [float("nan"), float("inf"), True, -5.0])
    def test_record_etag_poll_result_transitioned_sanitizes_base(self, bad_base: Any) -> None:
        state = empty_watcher_state()
        rec = record_etag_poll_result(
            state,
            "repo:pr",
            status_code=200,
            etag='"v1"',
            transitioned=True,
            base_seconds=bad_base,
        )
        assert rec["next_delay_s"] == 0.0
        assert math.isfinite(rec["next_delay_s"])

    @pytest.mark.parametrize(
        "bad_timeout",
        [True, False, 0, -1.0, float("nan"), float("inf"), "5"],
    )
    def test_poll_conditional_endpoint_rejects_invalid_timeout(self, bad_timeout: Any) -> None:
        state = empty_watcher_state()
        res = poll_conditional_endpoint(
            "https://example.invalid/ci",
            resource_key="repo:ci",
            state=state,
            fetcher=lambda _u, _h: (200, {}, b"{}"),
            timeout_s=bad_timeout,
        )
        assert res["status_code"] == 0
        assert res["not_modified"] is False
        assert res["transitions"] == []
        assert res["error"] == "invalid_timeout"
        assert res["zero_llm_tokens"] is True

    @pytest.mark.parametrize(
        "bad_body",
        [
            b"{not valid json",
            b'{"score": NaN}',
            b'{"score": Infinity}',
            b'{"score": -Infinity}',
        ],
    )
    def test_poll_conditional_endpoint_rejects_malformed_or_non_finite_json(
        self, bad_body: bytes
    ) -> None:
        state = empty_watcher_state()
        res = poll_conditional_endpoint(
            "https://example.invalid/ci",
            resource_key="repo:ci",
            state=state,
            fetcher=lambda _u, _h: (200, {"ETag": '"v1"'}, bad_body),
            transition_fn=lambda data: [{"data": data}],
        )
        assert res["status_code"] == 200
        assert res["not_modified"] is False
        assert res["transitions"] == []
        assert res["error"].startswith("invalid_json:")
        assert res["zero_llm_tokens"] is True

    @pytest.mark.parametrize(
        "bad_metric_key,bad_value",
        [
            ("steps", float("nan")),
            ("steps", float("inf")),
            ("steps", True),
            ("steps", "not-a-number"),
            ("context_pct", float("nan")),
            ("transcript_mb", float("-inf")),
            ("age_hours", False),
            ("compactions", "bad"),
        ],
    )
    def test_classify_shift_zone_fails_closed_to_red_on_invalid_metric(
        self, bad_metric_key: str, bad_value: Any
    ) -> None:
        res = classify_shift_zone({bad_metric_key: bad_value}, {})
        assert res["zone"] == ZONE_RED
        assert f"invalid_metric:{bad_metric_key}" in res["reasons"]

    def test_classify_shift_zone_valid_low_metrics_stays_green(self) -> None:
        res = classify_shift_zone(
            {"steps": 10, "turns": 5, "context_pct": 0.1, "transcript_mb": 0.5, "age_hours": 0.2},
            {},
        )
        assert res["zone"] == ZONE_GREEN
        assert res["reasons"] == []
        assert json.dumps(res)  # JSON-serializable cleanly
