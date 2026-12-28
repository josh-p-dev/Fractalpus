"""Behavioral regression tests for W3-B (#3411).

Covers:
1. Non-fatal vs. fatal circuit-breaker taxonomy in ``fractalpus.native_cutover.circuit_breaker``
   (verified against real persisted breaker state and real ``capability_ledger.jsonl`` output).
2. Per-retry permit/budget re-check, HTTP ``Retry-After`` honoring, and opaque key-fingerprint
   telemetry (``llm_retry`` / ``llm_error`` / ``llm_circuit_open``) in
   ``fractalpus.intel.openrouter_client`` (verified over a real loopback HTTP server and real
   ``BudgetLedger`` boundary).
3. Negation-preserving truncation in chronological order with ``history_was_truncated=True``
   tagging in ``fractalpus.intel.hook_accelerators``.
"""

from __future__ import annotations

from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from fractalpus.budget.ledger import BudgetLedger, InsufficientBudgetError
from fractalpus.infra.resilience import (
    CircuitConfig,
    CircuitRegistry,
    CircuitState as InfraCircuitState,
    ErrorClass,
)
from fractalpus.intel import hook_accelerators as ha
from fractalpus.intel.openrouter_client import OpenRouterClient, key_fingerprint
from fractalpus.native_cutover.circuit_breaker import (
    FATAL_ERROR_CATEGORIES,
    NON_FATAL_ERROR_CATEGORIES,
    CircuitState,
    NativeCircuitBreaker,
)


class _LoopbackOpenRouterServer:
    """Real loopback HTTP server driving OpenRouterClient through actual urllib HTTP I/O."""

    def __init__(self, handler_fn: Callable[[int, dict[str, Any]], tuple[int, dict[str, str], dict[str, Any]]]) -> None:
        self._handler_fn = handler_fn
        self.requests: list[dict[str, Any]] = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                body = json.loads(raw) if raw else {}
                attempt_idx = len(parent.requests)
                parent.requests.append(body)
                status, headers, payload = parent._handler_fn(attempt_idx, body)
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/api/v1/chat/completions"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _LoopbackOpenRouterServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


class _CountingBudgetLedger(BudgetLedger):
    """Real SQLite-backed BudgetLedger recording reserve/rollback/commit counts."""

    def __init__(self, db_path: Path, *, fail_on_reserve_call: int | None = None) -> None:
        super().__init__(db_path)
        self.reserve_calls = 0
        self.rollback_calls = 0
        self.commit_calls = 0
        self._fail_on_reserve_call = fail_on_reserve_call

    def reserve(self, *args: Any, **kwargs: Any) -> Any:
        self.reserve_calls += 1
        if self._fail_on_reserve_call is not None and self.reserve_calls == self._fail_on_reserve_call:
            raise InsufficientBudgetError("daily_budget_exceeded: test limit")
        return super().reserve(*args, **kwargs)

    def rollback(self, *args: Any, **kwargs: Any) -> Any:
        self.rollback_calls += 1
        return super().rollback(*args, **kwargs)

    def commit(self, *args: Any, **kwargs: Any) -> Any:
        self.commit_calls += 1
        return super().commit(*args, **kwargs)


# ---------------------------------------------------------------------------
# 1. NativeCircuitBreaker non-fatal vs. fatal taxonomy
# ---------------------------------------------------------------------------


def test_error_category_taxonomy_membership_and_disjointness() -> None:
    assert FATAL_ERROR_CATEGORIES == frozenset(
        {"execution", "timeout", "infra_error", "crash", "corrupt_output"}
    )
    assert NON_FATAL_ERROR_CATEGORIES == frozenset(
        {"validation", "gate_rejected", "user_cancelled", "policy_denied"}
    )
    assert FATAL_ERROR_CATEGORIES.isdisjoint(NON_FATAL_ERROR_CATEGORIES)


@pytest.mark.parametrize(
    "category",
    ["validation", "gate_rejected", "user_cancelled", "policy_denied", "Validation "],
)
def test_non_fatal_categories_never_increment_or_open_breaker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    category: str,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_LEDGER", raising=False)
    breaker = NativeCircuitBreaker(
        ops_dir / "breaker.json",
        failure_threshold=2,
        cooldown_seconds=60.0,
    )

    for _ in range(5):
        state = breaker.record_failure(
            "lane_target",
            reason=f"rejected:{category}",
            error_category=category,
            immediate_open=True,
        )
        assert state.failure_count == 0
        assert state.state == CircuitState.CLOSED
        assert breaker.allow_native("lane_target") is True

    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    entries = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert entries
    last = entries[-1]
    assert last["event_type"] == "invoked"
    detail = last["detail"]
    assert detail["action"] == "non_fatal_failure_ignored"
    assert detail["fatal"] is False
    assert detail["error_category"] == category.strip().lower()
    assert detail["decision_effect"]["behavioral_delta"]["changed"] is False


@pytest.mark.parametrize(
    "category",
    ["execution", "timeout", "infra_error", "crash", "corrupt_output"],
)
def test_fatal_categories_increment_and_trip_open(
    tmp_path: Path,
    category: str,
) -> None:
    breaker = NativeCircuitBreaker(
        tmp_path / "breaker.json",
        failure_threshold=2,
        cooldown_seconds=60.0,
    )
    s1 = breaker.record_failure("fatal_target", reason=f"err:{category}", error_category=category)
    assert s1.failure_count == 1
    assert s1.state == CircuitState.CLOSED

    s2 = breaker.record_failure("fatal_target", reason=f"err:{category}", error_category=category)
    assert s2.failure_count == 2
    assert s2.state == CircuitState.OPEN
    assert breaker.allow_native("fatal_target") is False


# ---------------------------------------------------------------------------
# 2. OpenRouterClient retry, Retry-After, permit/budget re-check, fingerprint
# ---------------------------------------------------------------------------


def test_key_fingerprint_is_opaque_and_never_exposes_prefix() -> None:
    raw_key = "sk-or-" + "v1-SUPERSECRET9876543210ABCDEF"
    fp = key_fingerprint(raw_key)
    assert fp.startswith("sha256:")
    assert len(fp) == len("sha256:") + 12
    assert "sk-or" not in fp
    assert raw_key[:8] not in fp
    assert "SUPERSECRET" not in fp
    assert key_fingerprint(None) == "none"
    assert key_fingerprint("") == "none"


def test_openrouter_retry_honors_retry_after_rechecks_permit_and_budget(
    tmp_path: Path,
) -> None:
    raw_key = "sk-or-" + "v1-RETRYSECRET1234567890"
    expected_fp = key_fingerprint(raw_key)
    events: list[tuple[str, dict[str, Any]]] = []
    sleeps: list[float] = []

    now = [100.0]
    registry = CircuitRegistry(clock=lambda: now[0])
    registry.register("openrouter", CircuitConfig.for_provider(failure_threshold=5))

    def _advance_sleep(delay_s: float) -> None:
        sleeps.append(delay_s)
        now[0] += delay_s

    ledger = _CountingBudgetLedger(tmp_path / "budget.sqlite")

    def _respond(attempt_idx: int, body: dict[str, Any]) -> tuple[int, dict[str, str], dict[str, Any]]:
        if attempt_idx == 0:
            return 429, {"Retry-After": "1.75"}, {"error": "rate limited"}
        return (
            200,
            {},
            {
                "model": body["model"],
                "choices": [{"message": {"role": "assistant", "content": "ok-after-retry"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    with _LoopbackOpenRouterServer(_respond) as server:
        client = OpenRouterClient(
            api_key=raw_key,
            endpoint=server.url,
            cache_enabled=False,
            budget_ledger=ledger,
            circuit_registry=registry,
            max_retries=2,
            retry_backoff_s=0.1,
            telemetry_callback=lambda ev, data: events.append((ev, data)),
            sleep_fn=_advance_sleep,
        )
        res = client.ask_text("hello retry")
        recorded_payloads = list(server.requests)
    ledger.close()

    assert res.ok is True
    assert res.text == "ok-after-retry"
    assert len(recorded_payloads) == 2
    assert sleeps == [1.75]
    # Budget must be reserved on each attempt, rolled back on retry, committed on success.
    assert ledger.reserve_calls == 2
    assert ledger.rollback_calls == 1
    assert ledger.commit_calls == 1

    # Verify zero invented caps in payload.
    for body in recorded_payloads:
        assert "max_tokens" not in body
        assert body.get("reasoning") is None

    retry_events = [d for ev, d in events if ev == "llm_retry"]
    assert len(retry_events) == 1
    assert retry_events[0]["key_fingerprint"] == expected_fp
    assert retry_events[0]["retry_after_s"] == 1.75
    assert retry_events[0]["delay_s"] == 1.75
    assert raw_key[:10] not in json.dumps(events)


def test_openrouter_circuit_open_emits_telemetry_without_http_call() -> None:
    raw_key = "sk-or-" + "v1-OPENSECRET000011112222"
    expected_fp = key_fingerprint(raw_key)
    events: list[tuple[str, dict[str, Any]]] = []

    registry = CircuitRegistry()
    breaker = registry.register("openrouter", CircuitConfig.for_provider(failure_threshold=1, timeout_s=300.0))
    permit = breaker.acquire(key=expected_fp)
    breaker.record_failure(ErrorClass.TRANSIENT, key=expected_fp, permit=permit)
    assert breaker.state() == InfraCircuitState.OPEN

    def _unexpected_call(attempt_idx: int, body: dict[str, Any]) -> tuple[int, dict[str, str], dict[str, Any]]:
        raise AssertionError("HTTP should not be invoked when circuit is OPEN")

    with _LoopbackOpenRouterServer(_unexpected_call) as server:
        client = OpenRouterClient(
            api_key=raw_key,
            endpoint=server.url,
            cache_enabled=False,
            circuit_registry=registry,
            max_retries=2,
            telemetry_callback=lambda ev, data: events.append((ev, data)),
            sleep_fn=lambda _: None,
        )
        res = client.ask_text("should short-circuit")
        assert server.requests == []

    assert res.ok is False
    assert res.error is not None and "llm_circuit_open" in res.error
    open_events = [d for ev, d in events if ev == "llm_circuit_open"]
    assert len(open_events) == 1
    assert open_events[0]["key_fingerprint"] == expected_fp
    assert raw_key[:10] not in json.dumps(events)


def test_openrouter_budget_failure_on_retry_releases_permit_without_opening(
    tmp_path: Path,
) -> None:
    raw_key = "sk-or-" + "v1-BUDGETSECRET99998888"
    events: list[tuple[str, dict[str, Any]]] = []
    registry = CircuitRegistry()
    breaker = registry.register("openrouter", CircuitConfig.for_provider(failure_threshold=2))
    ledger = _CountingBudgetLedger(tmp_path / "budget.sqlite", fail_on_reserve_call=2)

    def _always_503(attempt_idx: int, body: dict[str, Any]) -> tuple[int, dict[str, str], dict[str, Any]]:
        return 503, {}, {"error": "unavailable"}

    with _LoopbackOpenRouterServer(_always_503) as server:
        client = OpenRouterClient(
            api_key=raw_key,
            endpoint=server.url,
            cache_enabled=False,
            budget_ledger=ledger,
            daily_budget_usd=1.0,
            circuit_registry=registry,
            max_retries=2,
            telemetry_callback=lambda ev, data: events.append((ev, data)),
            sleep_fn=lambda _: None,
        )
        res = client.ask_text("retry budget check")
        assert len(server.requests) == 1
    ledger.close()

    assert res.ok is False
    assert res.error is not None and "daily_budget_exceeded" in res.error
    assert ledger.reserve_calls == 2
    assert ledger.rollback_calls == 1
    assert breaker.state() == InfraCircuitState.CLOSED
    err_events = [d for ev, d in events if ev == "llm_error"]
    assert len(err_events) == 1
    assert err_events[0]["error_category"] == "budget_exceeded"


def test_openrouter_permanent_error_emits_llm_error_no_retry_no_prefix() -> None:
    raw_key = "sk-or-" + "v1-PERMSECRET44445555"
    expected_fp = key_fingerprint(raw_key)
    events: list[tuple[str, dict[str, Any]]] = []

    def _fail_401(attempt_idx: int, body: dict[str, Any]) -> tuple[int, dict[str, str], dict[str, Any]]:
        return 401, {}, {"error": f"unauthorized for {raw_key}"}

    with _LoopbackOpenRouterServer(_fail_401) as server:
        client = OpenRouterClient(
            api_key=raw_key,
            endpoint=server.url,
            cache_enabled=False,
            max_retries=3,
            telemetry_callback=lambda ev, data: events.append((ev, data)),
            sleep_fn=lambda _: None,
        )
        res = client.ask_text("auth fail")
        assert len(server.requests) == 1

    assert res.ok is False
    err_events = [d for ev, d in events if ev == "llm_error"]
    assert len(err_events) == 1
    assert err_events[0]["key_fingerprint"] == expected_fp
    assert raw_key[:10] not in json.dumps(events)


# ---------------------------------------------------------------------------
# 3. hook_accelerators negation-preserving truncation
# ---------------------------------------------------------------------------


def test_truncate_preserving_negations_keeps_chronological_order_and_tag() -> None:
    filler = "INFO routine log line " * 600
    n1 = "USER: Don't touch production config files."
    n2 = "USER: Never skip unit tests before pushing."
    n3 = "USER: Do not invent token caps."
    n4 = "USER: Must not log raw API key prefixes."
    n5 = "USER: Use opaque SHA-256 fingerprints instead."
    text = "\n".join([filler, n1, filler, n2, n3, n4, n5, filler])
    assert len(text) > 20000

    out, truncated = ha.truncate_preserving_negations(
        text,
        20000,
        head_chars=2000,
        tail_chars=2000,
    )
    assert truncated is True
    assert "history_was_truncated=True" in out

    # All 5 negations from the omitted middle must survive verbatim in chronological order.
    positions = [out.index(n) for n in (n1, n2, n3, n4, n5)]
    assert positions == sorted(positions)


def test_truncate_preserving_negations_keeps_newest_when_block_overflows() -> None:
    old_neg = "Don't use legacy mode " + ("x" * 600)
    newest_neg = "Never delete the final safety invariant."
    lines = [old_neg] + [f"Do not ignore rule #{i} " + ("y" * 200) for i in range(40)] + [newest_neg]
    text = "\n".join(lines) + ("\n" + "filler " * 2000)

    out, truncated = ha.truncate_preserving_negations(
        text,
        4000,
        head_chars=200,
        tail_chars=200,
    )
    assert truncated is True
    assert "history_was_truncated=True" in out
    assert newest_neg in out
    marker_idx = out.index("preserved_negations")
    block = out[marker_idx:]
    assert block.rstrip().endswith(f"- {newest_neg}")


def test_truncate_preserving_negations_noop_when_within_limit() -> None:
    short = "Never break API compatibility."
    out, truncated = ha.truncate_preserving_negations(short, 1000)
    assert truncated is False
    assert out == short


def test_summarize_spooled_output_sends_preserved_negations_and_tags_result(
    tmp_path: Path,
) -> None:
    captured_prompts: list[str] = []

    def _capture(attempt_idx: int, body: dict[str, Any]) -> tuple[int, dict[str, str], dict[str, Any]]:
        captured_prompts.append(body["messages"][1]["content"])
        return (
            200,
            {},
            {
                "choices": [{"message": {"role": "assistant", "content": "digest ok"}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 5},
            },
        )

    with _LoopbackOpenRouterServer(_capture) as server:
        pad = ("A" * 100 + "\n") * 120
        neg = "USER: Never drop the newest negation during truncation."
        big_log = pad + neg + "\n" + pad
        result = ha.summarize_spooled_output(
            big_log,
            cache_dir=tmp_path / "cache",
            api_key="sk-or-" + "v1-testkey1234567890",
            base_url=server.url,
            enabled=True,
        )

    assert result["history_was_truncated"] is True
    assert captured_prompts
    sent = captured_prompts[0]
    assert "history_was_truncated=True" in sent
    assert neg in sent
