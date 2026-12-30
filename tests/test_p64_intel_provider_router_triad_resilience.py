"""Behavioral resilience tests for provider routing, SHA-256 cache integrity, 429/402 handling, and CognitiveTriad."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from urllib import error as urllib_error

import pytest

from fractalpus.intel.openrouter_client import (
    IntelCache,
    IntelResult,
    OpenRouterClient,
    compute_cache_key,
    redact_egress_text,
)
from fractalpus.intel.provider_router import (
    EU_OPENROUTER_BASE_URL,
    OPENROUTER_BASE_URL,
    RECOMMENDED_MODEL,
    ProviderHealthTracker,
    normalize_budget_policy,
    parse_retry_after,
    select_provider_route,
)
from fractalpus.intel.triad import CognitiveTriad


def _synthetic_api_key(tag: str = "test") -> str:
    """Build a synthetic API-key-shaped string dynamically (no literal tokens in source)."""
    return "sk" + f"-{tag}-" + ("a" * 16)


def _make_http_error(
    code: int,
    *,
    body: str = "{}",
    headers: dict[str, str] | None = None,
) -> urllib_error.HTTPError:
    return urllib_error.HTTPError(
        url="https://openrouter.ai/api/v1/chat/completions",
        code=code,
        msg=f"HTTP {code}",
        hdrs=headers or {},  # type: ignore[arg-type]
        fp=io.BytesIO(body.encode("utf-8")),
    )


class _FakeHTTPResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def _ok_chat_payload(text: str = "ok response", *, model: str | None = None) -> dict[str, Any]:
    return {
        "model": model or f"{RECOMMENDED_MODEL}:floor",
        "choices": [{"message": {"content": text}}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 8},
    }


# ---------------------------------------------------------------------------
# 1. Provider Routing & SS-10 Health Isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "expected_mode", "expected_base_url"),
    [
        ({"task_kind": "general"}, "balanced", OPENROUTER_BASE_URL),
        ({"task_kind": "bulk_logs"}, "floor", OPENROUTER_BASE_URL),
        ({"task_kind": "auto_composer", "needs_reasoning": True}, "deep_reasoning", OPENROUTER_BASE_URL),
        ({"privacy_mode": "privacy_strict"}, "privacy_strict", OPENROUTER_BASE_URL),
        ({"privacy_mode": "eu_in_region"}, "eu_in_region", EU_OPENROUTER_BASE_URL),
    ],
)
def test_select_provider_route_modes_and_price_sort(
    kwargs: dict[str, Any],
    expected_mode: str,
    expected_base_url: str,
) -> None:
    floor_model = f"{RECOMMENDED_MODEL}:floor"
    route = select_provider_route(model=floor_model, **kwargs)
    assert route["mode"] == expected_mode
    assert route["model"] == floor_model
    assert route["base_url"] == expected_base_url
    assert route["provider"]["sort"] == "price"
    assert route["uncapped"] is True

    if expected_mode in ("privacy_strict", "eu_in_region"):
        assert route["provider"]["data_collection"] == "deny"


def test_provider_health_ss10_isolation_402_429_vs_quality_failure() -> None:
    now = [100.0]
    tracker = ProviderHealthTracker(clock=lambda: now[0])

    tracker.record_transport_402("prov-billing", reason="credit_exhausted")
    tracker.record_transport_429("prov-ratelim", retry_after_s=15.0)

    assert tracker.is_provider_available("prov-billing") is False
    assert tracker.is_provider_available("prov-ratelim") is False
    assert tracker.is_provider_available("prov-healthy") is True

    ignored = tracker.ignored_providers()
    assert ignored == ["prov-billing", "prov-ratelim"]

    route = select_provider_route(health_tracker=tracker)
    assert route["provider"]["ignore"] == ["prov-billing", "prov-ratelim"]

    snap_402 = tracker.snapshot("prov-billing")
    snap_429 = tracker.snapshot("prov-ratelim")
    assert snap_402["quality_score"] == 1.0
    assert snap_402["quality_failures"] == 0
    assert snap_429["quality_score"] == 1.0
    assert snap_429["quality_failures"] == 0

    # Advancing past 429 cooldown restores rate-limited provider, not 402-isolated one.
    now[0] += 20.0
    assert tracker.is_provider_available("prov-ratelim") is True
    assert tracker.is_provider_available("prov-billing") is False

    # True quality failure DOES penalize quality_score and increment quality_failures.
    q_snap = tracker.record_quality_failure("prov-healthy", penalty=0.25)
    assert q_snap["quality_failures"] == 1
    assert q_snap["quality_score"] < 1.0


@pytest.mark.parametrize("raw_budget", [None, "unlimited", "uncapped", "NONE", ""])
def test_normalize_budget_policy_uncapped_defaults(raw_budget: str | None) -> None:
    policy = normalize_budget_policy(raw_budget)
    assert policy["uncapped"] is True
    assert policy["daily_budget_usd"] is None
    assert policy["mode"] == "unlimited"


def test_normalize_budget_policy_positive_and_invalid() -> None:
    capped = normalize_budget_policy(2.5)
    assert capped == {"daily_budget_usd": 2.5, "uncapped": False, "mode": "capped"}

    for bad in (True, False, 0, -1.5, float("nan"), float("inf"), "not-a-number"):
        with pytest.raises(ValueError):
            normalize_budget_policy(bad)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Deterministic SHA-256 Disk Cache & Fail-Closed Integrity
# ---------------------------------------------------------------------------


def test_compute_cache_key_ignores_ephemeral_fields() -> None:
    base = {"model": RECOMMENDED_MODEL, "messages": [{"role": "user", "content": "hi"}]}
    with_ephemeral = {
        **base,
        "timestamp": 1234567890,
        "request_id": "req-abc",
    }
    assert compute_cache_key(base) == compute_cache_key(with_ephemeral)


def test_intel_cache_put_get_and_integrity_digest_present(tmp_path: Path) -> None:
    cache = IntelCache(tmp_path / "intel_cache.sqlite")
    key = cache.make_key({"model": RECOMMENDED_MODEL, "prompt": "hello"})

    assert cache.get(key) is None

    cache.put(
        key,
        model=RECOMMENDED_MODEL,
        response_text="cached answer",
        input_tokens=10,
        output_tokens=5,
    )
    hit = cache.get(key)
    assert hit is not None
    assert hit["response_text"] == "cached answer"
    assert hit["model"] == RECOMMENDED_MODEL

    disk_file = cache.disk_dir / f"{key}.json"
    assert disk_file.is_file()
    raw = json.loads(disk_file.read_text(encoding="utf-8"))
    assert isinstance(raw.get("integrity_sha256"), str)
    assert len(raw["integrity_sha256"]) == 64


@pytest.mark.parametrize("tamper_field", ["response_text", "model", "integrity_sha256"])
def test_intel_cache_tampered_disk_entry_fails_closed_and_purges(
    tmp_path: Path,
    tamper_field: str,
) -> None:
    cache = IntelCache(tmp_path / "intel_cache.sqlite")
    key = cache.make_key({"model": RECOMMENDED_MODEL, "prompt": f"tamper-{tamper_field}"})
    cache.put(
        key,
        model=RECOMMENDED_MODEL,
        response_text="authentic",
        input_tokens=7,
        output_tokens=3,
    )

    disk_file = cache.disk_dir / f"{key}.json"
    data = json.loads(disk_file.read_text(encoding="utf-8"))
    data[tamper_field] = "tampered-value"
    disk_file.write_text(json.dumps(data), encoding="utf-8")

    assert cache.get(key) is None
    assert not disk_file.exists()


def test_intel_cache_corrupted_json_fails_closed_and_purges(tmp_path: Path) -> None:
    cache = IntelCache(tmp_path / "intel_cache.sqlite")
    key = cache.make_key({"model": RECOMMENDED_MODEL, "prompt": "corrupt"})
    disk_file = cache.disk_dir / f"{key}.json"
    disk_file.write_text("{truncated json", encoding="utf-8")

    assert cache.get(key) is None
    assert not disk_file.exists()


# ---------------------------------------------------------------------------
# 3. 429 / Retry-After Parsing & Backoff Resilience + 402 Fail-Fast
# ---------------------------------------------------------------------------


def test_parse_retry_after_delta_http_date_and_exception_headers() -> None:
    assert parse_retry_after("12") == pytest.approx(12.0)
    assert parse_retry_after(3.5) == pytest.approx(3.5)

    now_epoch = 1_700_000_000.0
    future_dt = datetime.fromtimestamp(now_epoch, tz=timezone.utc) + timedelta(seconds=30)
    http_date = format_datetime(future_dt, usegmt=True)
    assert parse_retry_after(http_date, now_epoch=now_epoch) == pytest.approx(30.0, abs=1.0)

    exc = _make_http_error(429, headers={"Retry-After": "7"})
    assert parse_retry_after(exc) == pytest.approx(7.0)


def test_openrouter_client_retries_429_with_retry_after_no_quality_penalty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    calls = [0]

    def _fake_urlopen(_req: Any, timeout: float = 30.0) -> _FakeHTTPResponse:
        calls[0] += 1
        if calls[0] == 1:
            raise _make_http_error(
                429,
                body='{"error":{"message":"rate limit exceeded"}}',
                headers={"Retry-After": "1.25"},
            )
        return _FakeHTTPResponse(_ok_chat_payload("recovered after 429"))

    monkeypatch.setattr("fractalpus.intel.openrouter_client.urllib_request.urlopen", _fake_urlopen)

    tracker = ProviderHealthTracker()
    client = OpenRouterClient(
        api_key=_synthetic_api_key("retry"),
        cache_path=tmp_path / "cache.sqlite",
        max_retries=2,
        retry_backoff_s=0.1,
        sleep_fn=sleeps.append,
        provider_health=tracker,
        auto_provider_routing=True,
    )
    res = client.ask_text("ping")
    assert res.ok is True
    assert res.text == "recovered after 429"
    assert calls[0] == 2
    assert sleeps and sleeps[0] == pytest.approx(1.25)

    snap = tracker.snapshot(client.circuit_name)
    assert snap["quality_score"] == 1.0
    assert snap["quality_failures"] == 0


def test_openrouter_client_402_fails_fast_and_isolates_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = [0]

    def _fake_urlopen(_req: Any, timeout: float = 30.0) -> _FakeHTTPResponse:
        calls[0] += 1
        raise _make_http_error(
            402,
            body='{"error":{"message":"insufficient credits"}}',
        )

    monkeypatch.setattr("fractalpus.intel.openrouter_client.urllib_request.urlopen", _fake_urlopen)

    sleeps: list[float] = []
    tracker = ProviderHealthTracker()
    client = OpenRouterClient(
        api_key=_synthetic_api_key("402"),
        cache_path=tmp_path / "cache.sqlite",
        max_retries=3,
        sleep_fn=sleeps.append,
        provider_health=tracker,
    )
    res = client.ask_text("ping")
    assert res.ok is False
    assert calls[0] == 1
    assert sleeps == []
    assert tracker.is_provider_available(client.circuit_name) is False

    snap = tracker.snapshot(client.circuit_name)
    assert snap["credit_exhausted"] is True
    assert snap["quality_score"] == 1.0
    assert snap["quality_failures"] == 0


# ---------------------------------------------------------------------------
# 4. CognitiveTriad Cascade S0 -> S1 -> S2
# ---------------------------------------------------------------------------


class _StubOpenRouterClient:
    def __init__(self, result: IntelResult) -> None:
        self._result = result
        self.calls: list[str] = []

    def ask_text(self, prompt: str, **_kwargs: Any) -> IntelResult:
        self.calls.append(prompt)
        return self._result

    def ask_json(self, prompt: str, **_kwargs: Any) -> IntelResult:
        self.calls.append(prompt)
        return self._result


def test_triad_full_s0_s1_s2_verify_act_path() -> None:
    client = _StubOpenRouterClient(
        IntelResult(ok=True, text="final answer", model=f"{RECOMMENDED_MODEL}:floor", input_tokens=5, output_tokens=4)
    )
    triad = CognitiveTriad(
        openrouter_client=client,  # type: ignore[arg-type]
        blood_fn=lambda s: s.strip(),
        jev_fn=lambda _s: {"decision": "act"},
        verify_fn=lambda _s, _r: {"decision": "act"},
    )
    receipt = triad.run("  hello triad  ")
    assert receipt.ok is True
    assert receipt.escalated is False
    assert receipt.final_output == "final answer"
    assert receipt.layers_fired == ("s0_blood", "s1_jev_gate", "s2_embedded", "s1_jev_verify")
    assert receipt.decision_effect is not None
    assert receipt.decision_effect["outcome"] == "act"
    assert receipt.decision_effect["claimed_state"] == "EFFECTIVE"


@pytest.mark.parametrize("gate_decision", ["escalate", "hold"])
def test_triad_s1_gate_skips_s2_and_escalates_redacted_payload(gate_decision: str) -> None:
    synthetic_key = _synthetic_api_key("egress")
    captured: list[dict[str, Any]] = []
    client = _StubOpenRouterClient(IntelResult(ok=True, text="should not run"))

    triad = CognitiveTriad(
        openrouter_client=client,  # type: ignore[arg-type]
        jev_fn=lambda _s: gate_decision,
        escalation_handler=lambda payload: captured.append(payload) or {"queued": True},
    )
    receipt = triad.run(f"secret token is {synthetic_key}")
    assert receipt.ok is True
    assert receipt.escalated is True
    assert receipt.s1_gate_decision == gate_decision
    assert client.calls == []
    assert "s2_embedded" not in receipt.layers_fired
    assert len(captured) == 1
    assert synthetic_key not in json.dumps(captured[0])


def test_triad_s2_failure_429_escalates_with_structured_metadata() -> None:
    client = _StubOpenRouterClient(
        IntelResult(
            ok=False,
            error="rate limited",
            error_category="transport_429",
            status_code=429,
            retry_after_s=4.5,
        )
    )
    triad = CognitiveTriad(openrouter_client=client)  # type: ignore[arg-type]
    receipt = triad.run("do work")
    assert receipt.ok is False
    assert receipt.escalated is True
    assert receipt.escalation_payload is not None
    assert receipt.escalation_payload["error_category"] == "transport_429"
    assert receipt.escalation_payload["status_code"] == 429
    assert receipt.escalation_payload["retry_after_s"] == pytest.approx(4.5)


def test_triad_s1_gate_exception_fails_open_to_s2() -> None:
    client = _StubOpenRouterClient(
        IntelResult(ok=True, text="s2 succeeded", model=f"{RECOMMENDED_MODEL}:floor")
    )

    def _boom_gate(_s: str) -> Any:
        raise RuntimeError("s1 offline")

    triad = CognitiveTriad(
        openrouter_client=client,  # type: ignore[arg-type]
        jev_fn=_boom_gate,
    )
    receipt = triad.run("continue")
    assert receipt.ok is True
    assert receipt.s1_gate_decision == "fallback_error"
    assert receipt.final_output == "s2 succeeded"
    assert "s2_embedded" in receipt.layers_fired


def test_triad_s1_verify_rejection_and_exception_escalate() -> None:
    client = _StubOpenRouterClient(
        IntelResult(ok=True, text="draft output", model=f"{RECOMMENDED_MODEL}:floor")
    )
    triad_reject = CognitiveTriad(
        openrouter_client=client,  # type: ignore[arg-type]
        verify_fn=lambda _s, _r: "reject",
    )
    r_rej = triad_reject.run("check reject")
    assert r_rej.ok is False
    assert r_rej.escalated is True
    assert r_rej.s1_verify_decision == "reject"

    def _boom_verify(_s: str, _r: IntelResult) -> Any:
        raise RuntimeError("verify crashed")

    triad_err = CognitiveTriad(
        openrouter_client=client,  # type: ignore[arg-type]
        verify_fn=_boom_verify,
    )
    r_err = triad_err.run("check err")
    assert r_err.ok is False
    assert r_err.escalated is True
    assert r_err.error == "s1_verify_error"


def test_redact_egress_text_scrubs_synthetic_token() -> None:
    synthetic_key = _synthetic_api_key("scrub")
    redacted = redact_egress_text(f"Authorization: Bearer {synthetic_key} key={synthetic_key}")
    assert synthetic_key not in redacted
    assert "[REDACTED" in redacted
