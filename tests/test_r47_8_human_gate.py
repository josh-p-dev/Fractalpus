"""Mandatory human handoffs must survive retries, cache changes and route selection."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from fractalpus.ghost_hands.blood_browser_adapter import (
    BloodBrowserFetchResult,
    BrowserPreflightError,
    EscalationReason,
    TierAffinityCache,
)
from fractalpus.ghost_hands.hybrid_dispatch import HybridDispatcher
from fractalpus.ghost_hands.errors import PermissionDeniedError
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.tier_policy import SsrfBlockedError, fence_web_content_with_telemetry


def test_turnstile_retry_requires_verified_clearance_even_after_cache_clear(tmp_path: Path) -> None:
    origin = "https://turnstile.example.org"
    action = dict(tab="primary", target="link:Continue", origin=origin)
    calls = []
    approvals = {}

    def browse(**kwargs):
        calls.append("blood")
        return {"ok": True, "html": "<div class='cf-turnstile'></div>"}

    def actuate(**kwargs):
        calls.append("actuator")
        return {"ok": True}

    def verify(site, pause_id, reason, proof):
        return approvals.get(proof) == (site, pause_id, reason)

    dispatcher = HybridDispatcher(
        tier_b_state_dir=tmp_path,
        blood_browser_invoker=browse, cdp_invoker=actuate, tier_b_verifier=verify
    )
    first = dispatcher.dispatch(**action)
    assert first.details["handoff_signal"]["category"] == "turnstile"
    dispatcher.affinity_cache.clear()
    assert not dispatcher.clear_tier_b_pause(origin, True)
    retry = dispatcher.dispatch(**action)
    other = HybridDispatcher(tier_b_state_dir=tmp_path, cdp_invoker=actuate, vision_fallback=actuate)
    bypass = other.dispatch(
        tab="secondary", target="button:Next", force_vision=True,
        origin="https://TURNSTILE.example.org:443/next",
    )
    for receipt in (first, retry, bypass):
        assert receipt.route_taken == "tier_b_human_handoff"
        assert receipt.ok is False
        assert receipt.details["pause_id"] == first.details["pause_id"]
    assert calls == ["blood"]

    # The original verifier must approve this particular challenge, once.
    proof = object()
    approvals[proof] = (origin, first.details["pause_id"], "CAPTCHA_OR_ANTIBOT_WALL")
    assert dispatcher.clear_tier_b_pause(origin, proof)
    assert other.dispatch(**action).route_taken == "cdp_invoke"
    assert calls == ["blood", "actuator"]
    new_pause = dispatcher.dispatch(**action)
    assert new_pause.details["pause_id"] != first.details["pause_id"]
    assert not dispatcher.clear_tier_b_pause(origin, proof)
    assert other.dispatch(**action).route_taken == "tier_b_human_handoff"
    assert calls == ["blood", "actuator", "blood"]


@pytest.mark.parametrize("reason", [
    EscalationReason.TIER_B_SENSITIVE_ACTION,
    EscalationReason.AUTH_LOGIN_OR_MFA_WALL,
    EscalationReason.CAPTCHA_OR_ANTIBOT_WALL,
    EscalationReason.AUTH_SESSION_REQUIRED,
])
def test_enum_alone_blocks_first_dispatch_and_retry(reason: EscalationReason, tmp_path: Path) -> None:
    origin = f"https://{reason.value.replace('_', '-')}.example.org"
    fenced = fence_web_content_with_telemetry("", source_url=origin)
    result = BloodBrowserFetchResult(
        ok=False, url=origin, final_url=origin, status_code=200, title="", markdown="",
        html="", fenced_content=fenced, telemetry=fenced.telemetry, requires_tier2=True,
        escalation_reason=reason, backend_kind="stdio", elapsed_ms=1.0,
    )
    calls = []

    def browse(**kwargs):
        calls.append("blood")
        return result

    def cdp(**kwargs):
        calls.append("cdp")
        return {"ok": True}

    dispatcher = HybridDispatcher(tier_b_state_dir=tmp_path, blood_browser_invoker=browse, cdp_invoker=cdp)
    for _ in range(2):
        receipt = dispatcher.dispatch(tab="test", target="button:Submit", origin=origin)
        assert receipt.route_taken == "tier_b_human_handoff"
        assert receipt.details["escalation_reason"] == reason.value
        assert receipt.details["handoff_signal"]["required"] is True
        assert not dispatcher.clear_tier_b_pause(origin, receipt.details["pause_id"])
        assert dispatcher.affinity_cache.lookup(origin) is None
    assert calls == ["blood"]


def test_legacy_cached_human_wall_blocks_even_forced_vision(tmp_path: Path) -> None:
    origin = "https://legacy-wall.example.org"
    cache = TierAffinityCache()
    cache.record(origin, tier="chrome_tier2", reason=EscalationReason.AUTH_LOGIN_OR_MFA_WALL)
    dispatcher = HybridDispatcher(tier_b_state_dir=tmp_path, affinity_cache=cache)
    for forced in (True, False):
        receipt = dispatcher.dispatch(
            tab="test", target="button:Submit", origin=origin, force_vision=forced
        )
        assert receipt.route_taken == "tier_b_human_handoff"
        assert cache.lookup(origin) is None


@pytest.mark.parametrize("denial", [SsrfBlockedError, BrowserPreflightError, PrivatePathViolationError])
def test_terminal_denials_never_enter_affinity_or_cdp(denial, tmp_path: Path) -> None:
    origin = "https://denied.example.org"
    calls = []

    def blocked(**kwargs):
        calls.append("denied")
        raise denial("blocked")

    def cdp(**kwargs):
        calls.append("cdp")
        return {"ok": True}

    dispatcher = HybridDispatcher(tier_b_state_dir=tmp_path, blood_browser_invoker=blocked, cdp_invoker=cdp)
    for _ in range(2):
        with pytest.raises(denial):
            dispatcher.dispatch(tab="test", target="link:Go", origin=origin)
        assert dispatcher.affinity_cache.lookup(origin) is None
    assert calls == ["denied", "denied"]


@pytest.mark.parametrize("reason", ["ssrf_blocked", EscalationReason.NETWORK_OR_TLS_MISMATCH])
def test_result_or_cached_security_denial_cannot_authorize_cdp(reason, tmp_path: Path) -> None:
    origin = "https://denial.example.org"
    cache = TierAffinityCache()
    calls = []

    def browse(**kwargs):
        calls.append("blood")
        return {"ok": False, "requires_tier2": True, "escalation_reason": reason}

    def cdp(**kwargs):
        calls.append("cdp")
        return {"ok": True}

    dispatcher = HybridDispatcher(
        tier_b_state_dir=tmp_path, affinity_cache=cache, blood_browser_invoker=browse, cdp_invoker=cdp
    )
    action = dict(tab="test", target="link:Go", origin=origin)
    with pytest.raises(PermissionDeniedError):
        dispatcher.dispatch(**action)
    assert cache.lookup(origin) is None
    cache.record(origin, tier="chrome_tier2", reason=reason)
    with pytest.raises(PermissionDeniedError):
        dispatcher.dispatch(**action)
    assert calls == ["blood"]


def test_overlapping_dispatch_cannot_outrun_gate(tmp_path: Path) -> None:
    action = dict(tab="test", target="button:Continue", origin="https://overlap.example.org")
    started = Event()
    release = Event()
    calls = []

    def browse(**kwargs):
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("release did not arrive")
        return {"escalation_reason": "TIER_B_SENSITIVE_ACTION"}

    def cdp(**kwargs):
        calls.append("cdp")
        return {"ok": True}

    first = HybridDispatcher(tier_b_state_dir=tmp_path, blood_browser_invoker=browse, cdp_invoker=cdp)
    second = HybridDispatcher(tier_b_state_dir=tmp_path, cdp_invoker=cdp)
    with ThreadPoolExecutor(max_workers=2) as pool:
        initial = pool.submit(first.dispatch, **action)
        assert started.wait(timeout=5)
        retry = pool.submit(second.dispatch, **action)
        release.set()
        assert initial.result(timeout=5).route_taken == "tier_b_human_handoff"
        assert retry.result(timeout=5).route_taken == "tier_b_human_handoff"
    assert calls == []


def test_pause_survives_process_exit_until_authenticated_clearance(tmp_path: Path) -> None:
    origin = "https://restart.example.org"
    producer = """
import sys
from pathlib import Path
from fractalpus.ghost_hands.hybrid_dispatch import HybridDispatcher
dispatcher = HybridDispatcher(
    tier_b_state_dir=Path(sys.argv[1]),
    blood_browser_invoker=lambda **kwargs: {"html": "<div class='cf-turnstile'></div>"},
)
receipt = dispatcher.dispatch(tab="first", target="button:Submit", origin=sys.argv[2])
print(receipt.details["pause_id"])
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", producer, str(tmp_path), origin + "/private?code=secret"],
        text=True, capture_output=True, check=True, timeout=30,
    )
    pause_id = result.stdout.strip()
    record, = tmp_path.glob("*.json")
    assert "restart.example.org" not in record.name
    reason = "CAPTCHA_OR_ANTIBOT_WALL"
    assert json.loads(record.read_text(encoding="utf-8")) == {"pause_id": pause_id, "reason": reason}
    approved = object()
    calls = []

    def verify(site, challenge, category, proof):
        return (site, challenge, category) == (origin, pause_id, reason) and proof is approved

    def cdp(**kwargs):
        calls.append("cdp")
        return {"ok": True}

    dispatcher = HybridDispatcher(tier_b_state_dir=tmp_path, tier_b_verifier=verify, cdp_invoker=cdp)
    action = dict(tab="retry", target="button:Submit", origin=origin)
    assert not dispatcher.clear_tier_b_pause(origin, pause_id)
    retry = dispatcher.dispatch(**action)
    assert retry.route_taken == "tier_b_human_handoff"
    assert retry.details["pause_id"] == pause_id
    assert calls == []
    assert dispatcher.clear_tier_b_pause(origin, approved)
    assert dispatcher.dispatch(**action).route_taken == "cdp_invoke"
    assert calls == ["cdp"]
