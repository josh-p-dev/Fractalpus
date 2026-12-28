"""Behavioral regression tests for W3-B (#3411).

Covers:
1. Non-fatal vs. fatal circuit-breaker taxonomy in ``fractalpus.native_cutover.circuit_breaker``.
2. Per-retry permit/budget re-check, HTTP ``Retry-After`` honoring, and opaque key-fingerprint
   telemetry (``llm_retry`` / ``llm_error`` / ``llm_circuit_open``) in
   ``fractalpus.intel.openrouter_client``.
3. Negation-preserving truncation in chronological order with ``history_was_truncated=True``
   tagging in ``fractalpus.intel.hook_accelerators``.
"""

from __future__ import annotations

from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import threading
from typing import Any
from urllib import error as urllib_error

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
from fractalpus.native_cutover import circuit_breaker as cb
from fractalpus.native_cutover.circuit_breaker import (
    FATAL_ERROR_CATEGORIES,
    NON_FATAL_ERROR_CATEGORIES,
    CircuitState,
    NativeCircuitBreaker,
)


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
    emitted: list[dict[str, Any]] = []

    def _capture_emit(**kwargs: Any) -> dict[str, Any]:
        emitted.append(kwargs)
        return kwargs

    monkeypatch.setattr(cb, "_emit_circuit_breaker_decision_effect", _capture_emit)
    breaker = NativeCircuitBreaker(
        tmp_path / "breaker.json",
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

    assert emitted
    last = emitted[-1]
    assert last["action"] == "non_fatal_failure_ignored"
    assert last["effective"] is False
    assert last["detail"]["fatal"] is False
    assert last["detail"]["error_category"] == category.strip().lower()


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


def _make_http_error(code: int, retry_after: str | None = None, body: str = "error") -> urllib_error.HTTPError:
    hdrs = Message()
    if retry_after is not None:
        hdrs["Retry-After"] = retry_after
    return urllib_error.HTTPError(
        url="https://openrouter.ai/api/v1/chat/completions",
        code=code,
        msg=body,
        hdrs=hdrs,
        fp=io.BytesIO(body.encode("utf-8")),
    )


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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_key = "sk-or-" + "v1-RETRYSECRET1234567890"
    expected_fp = key_fingerprint(raw_key)
    events: list[tuple[str, dict[str, Any]]] = []
    sleeps: list[float] = []
    payloads: list[dict[str, Any]] = []
    attempts = {"count": 0}

    now = [100.0]
    registry = CircuitRegistry(clock=lambda: now[0])
    registry.register("openrouter", CircuitConfig.for_provider(failure_threshold=5))

    def _advance_sleep(delay_s: float) -> None:
        sleeps.append(delay_s)
        now[0] += delay_s

    ledger = BudgetLedger(tmp_path / "budget.sqlite")
    reserve_calls = {"count": 0}
    rollback_calls = {"count": 0}
    commit_calls = {"count": 0}
    orig_reserve = ledger.reserve
    orig_rollback = ledger.rollback
    orig_commit = ledger.commit

    def _wrapped_reserve(*args: Any, **kwargs: Any) -> Any:
        reserve_calls["count"] += 1
        return orig_reserve(*args, **kwargs)

    def _wrapped_rollback(*args: Any, **kwargs: Any) -> Any:
        rollback_calls["count"] += 1
        return orig_rollback(*args, **kwargs)

    def _wrapped_commit(*args: Any, **kwargs: Any) -> Any:
        commit_calls["count"] += 1
        return orig_commit(*args, **kwargs)

    monkeypatch.setattr(ledger, "reserve", _wrapped_reserve)
    monkeypatch.setattr(ledger, "rollback", _wrapped_rollback)
    monkeypatch.setattr(ledger, "commit", _wrapped_commit)

    client = OpenRouterClient(
        api_key=raw_key,
        cache_enabled=False,
        budget_ledger=ledger,
        circuit_registry=registry,
        max_retries=2,
        retry_backoff_s=0.1,
        telemetry_callback=lambda ev, data: events.append((ev, data)),
        sleep_fn=_advance_sleep,
    )

    def _fake_post(payload: dict[str, Any], *, api_key: str) -> dict[str, Any]:
        payloads.append(dict(payload))
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise _make_http_error(429, retry_after="1.75", body="rate limited")
        return {
            "model": payload["model"],
            "choices": [{"message": {"role": "assistant", "content": "ok-after-retry"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

    monkeypatch.setattr(client, "_post_chat_completions", _fake_post)

    res = client.ask_text("hello retry")
    ledger.close()

    assert res.ok is True
    assert res.text == "ok-after-retry"
    assert attempts["count"] == 2
    assert sleeps == [1.75]
    # Budget must be reserved on each attempt, rolled back on retry, committed on success.
    assert reserve_calls["count"] == 2
    assert rollback_calls["count"] == 1
    assert commit_calls["count"] == 1

    # Verify zero invented caps in payload.
    for body in payloads:
        assert "max_tokens" not in body
        assert body.get("reasoning") is None

    retry_events = [d for ev, d in events if ev == "llm_retry"]
    assert len(retry_events) == 1
    assert retry_events[0]["key_fingerprint"] == expected_fp
    assert retry_events[0]["retry_after_s"] == 1.75
    assert retry_events[0]["delay_s"] == 1.75
    assert raw_key[:10] not in json.dumps(events)


def test_openrouter_circuit_open_emits_telemetry_without_http_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_key = "sk-or-" + "v1-OPENSECRET000011112222"
    expected_fp = key_fingerprint(raw_key)
    events: list[tuple[str, dict[str, Any]]] = []
    http_called = {"count": 0}

    registry = CircuitRegistry()
    breaker = registry.register("openrouter", CircuitConfig.for_provider(failure_threshold=1, timeout_s=300.0))
    permit = breaker.acquire(key=expected_fp)
    breaker.record_failure(ErrorClass.TRANSIENT, key=expected_fp, permit=permit)
    assert breaker.state() == InfraCircuitState.OPEN

    client = OpenRouterClient(
        api_key=raw_key,
        cache_enabled=False,
        circuit_registry=registry,
        max_retries=2,
        telemetry_callback=lambda ev, data: events.append((ev, data)),
        sleep_fn=lambda _: None,
    )

    def _should_not_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        http_called["count"] += 1
        raise AssertionError("HTTP should not be invoked when circuit is OPEN")

    monkeypatch.setattr(client, "_post_chat_completions", _should_not_run)
    res = client.ask_text("should short-circuit")

    assert res.ok is False
    assert res.error is not None and "llm_circuit_open" in res.error
    assert http_called["count"] == 0
    open_events = [d for ev, d in events if ev == "llm_circuit_open"]
    assert len(open_events) == 1
    assert open_events[0]["key_fingerprint"] == expected_fp
    assert raw_key[:10] not in json.dumps(events)


def test_openrouter_budget_failure_on_retry_releases_permit_without_opening(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_key = "sk-or-" + "v1-BUDGETSECRET99998888"
    events: list[tuple[str, dict[str, Any]]] = []
    registry = CircuitRegistry()
    breaker = registry.register("openrouter", CircuitConfig.for_provider(failure_threshold=2))

    reserve_attempts = {"count": 0}
    client = OpenRouterClient(
        api_key=raw_key,
        cache_enabled=False,
        daily_budget_usd=1.0,
        circuit_registry=registry,
        max_retries=2,
        telemetry_callback=lambda ev, data: events.append((ev, data)),
        sleep_fn=lambda _: None,
    )

    def _reserve_once_then_fail(*args: Any, **kwargs: Any) -> tuple[float, str | None]:
        reserve_attempts["count"] += 1
        if reserve_attempts["count"] == 1:
            return 0.01, "res-1"
        raise InsufficientBudgetError("daily_budget_exceeded: test limit")

    monkeypatch.setattr(client, "_reserve_budget", _reserve_once_then_fail)
    monkeypatch.setattr(
        client,
        "_post_chat_completions",
        lambda *a, **kw: (_ for _ in ()).throw(_make_http_error(503, body="unavailable")),
    )

    res = client.ask_text("retry budget check")
    assert res.ok is False
    assert res.error is not None and "daily_budget_exceeded" in res.error
    assert reserve_attempts["count"] == 2
    assert breaker.state() == InfraCircuitState.CLOSED
    err_events = [d for ev, d in events if ev == "llm_error"]
    assert len(err_events) == 1
    assert err_events[0]["error_category"] == "budget_exceeded"


def test_openrouter_permanent_error_emits_llm_error_no_retry_no_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_key = "sk-or-" + "v1-PERMSECRET44445555"
    expected_fp = key_fingerprint(raw_key)
    events: list[tuple[str, dict[str, Any]]] = []
    calls = {"count": 0}

    client = OpenRouterClient(
        api_key=raw_key,
        cache_enabled=False,
        max_retries=3,
        telemetry_callback=lambda ev, data: events.append((ev, data)),
        sleep_fn=lambda _: None,
    )

    def _fail_401(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["count"] += 1
        raise _make_http_error(401, body=f"unauthorized for {raw_key}")

    monkeypatch.setattr(client, "_post_chat_completions", _fail_401)
    res = client.ask_text("auth fail")

    assert res.ok is False
    assert calls["count"] == 1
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
    # Newest appears after older surviving negations in the preserved block.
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

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            body = json.loads(raw)
            captured_prompts.append(body["messages"][1]["content"])
            resp = {
                "choices": [{"message": {"role": "assistant", "content": "digest ok"}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 5},
            }
            data = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    url = f"http://127.0.0.1:{server.server_address[1]}/api/v1/chat/completions"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        pad = ("A" * 100 + "\n") * 120
        neg = "USER: Never drop the newest negation during truncation."
        big_log = pad + neg + "\n" + pad
        result = ha.summarize_spooled_output(
            big_log,
            cache_dir=tmp_path / "cache",
            api_key="sk-or-" + "v1-testkey1234567890",
            base_url=url,
            enabled=True,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    assert result["history_was_truncated"] is True
    assert captured_prompts
    sent = captured_prompts[0]
    assert "history_was_truncated=True" in sent
    assert neg in sent
