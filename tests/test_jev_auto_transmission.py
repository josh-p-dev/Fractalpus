"""Behavioral tests for ``fractalpus.auto_transmission``."""

from __future__ import annotations

import copy
import json
import os
from typing import Any

import pytest

from fractalpus import auto_transmission as at
from fractalpus import jev_adapter


class _FakeResp:
    """Minimal HTTP response shim for ``opener`` injection."""

    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _make_jev_opener(payload: dict[str, Any] | bytes) -> Any:
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")

    def _opener(req: Any, timeout: float = 1.4) -> _FakeResp:  # noqa: ARG001
        return _FakeResp(raw)

    return _opener


def _base_cfg() -> dict[str, Any]:
    return {
        "banned_models": {
            "universal_substrings": [
                "flash_lite",
                "flash-lite",
                "claude",
                "anthropic",
                "opus",
                "sonnet",
                "haiku",
                "hydrogen",
            ],
            "child_only_substrings": ["neon-xhigh"],
        },
        "models": {
            "l0": "gemini-4-neon-xhigh",
            "l1": "gemini-4-neon-high",
            "l2": "gemini-4-neon-high",
            "l3": "gemini-4-neon-high",
            "worker": "gemini-helium-high",
            "allowed_l0_models": ["gemini-4-neon-xhigh"],
            "allowed_child_models": [
                "gemini-4-neon-high",
                "gemini-helium-high",
            ],
        },
        "gear_state": {"min_gear": "eco", "max_gear": "overdrive"},
        "gears": {
            "eco": {"models": {"l1": ["gemini-helium-high"], "l2": ["gemini-helium-high"], "l3": ["gemini-helium-high"], "worker": ["gemini-helium-high"]}},
            "cruise": {"models": {"l1": ["gemini-4-neon-high"], "l2": ["gemini-4-neon-high"], "l3": ["gemini-helium-high"], "worker": ["gemini-helium-high"]}},
            "high": {"models": {"l1": ["gemini-4-neon-high"], "l2": ["gemini-4-neon-high"], "l3": ["gemini-4-neon-high"], "worker": ["gemini-4-neon-high"]}},
            "overdrive": {"models": {"l1": ["gemini-4-neon-high"], "l2": ["gemini-4-neon-high"], "l3": ["gemini-4-neon-high"], "worker": ["gemini-4-neon-high"]}},
        },
        "jev": {"enabled": True, "live_hooks": {"route_model": True}},
    }


@pytest.mark.parametrize("level", ["l1", "l2", "l3", "worker"])
def test_deterministic_gear_shifting_across_levels(level: str) -> None:
    cfg = _base_cfg()
    cases = [
        ("eco", "Fix README typo", ["docs/README.md"], 0),
        ("cruise", "Add helper parser", ["src/parser.py"], 0),
        ("high", "Update hook guard", ["hooks/guard.py"], 0),
        ("overdrive", "Retry security isolation", ["hooks/guard.py"], 2),
    ]
    for expected_gear, title, globs, retries in cases:
        sig = at.extract_task_signals(
            level=level,
            role="builder",
            title=title,
            owned_globs=globs,
            retry_count=retries,
        )
        gear, rationale, _ = at.deterministic_gear_score(
            level=level,
            role="builder",
            title=title,
            owned_globs=globs,
            retry_count=retries,
            signals=sig,
        )
        assert gear == expected_gear
        assert rationale.startswith("deterministic:")

        decision = at.select_transmission_gear_and_model(
            level=level,
            role="builder",
            title=title,
            owned_globs=globs,
            retry_count=retries,
            cfg=cfg,
            use_jev=False,
            emit_ledger=False,
        )
        assert decision.gear == expected_gear
        assert decision.source == "deterministic_fallback"
        assert decision.jev_call_id is None
        assert decision.selected_model in decision.tier_range


def test_mocked_jev_hosted_unwraps_answers_gear(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-key")
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    payload = {
        "model": "jev-1.16.0",
        "answers": {
            "gear": {
                "choice": "high",
                "probabilities": {"eco": 0.05, "cruise": 0.1, "high": 0.8, "overdrive": 0.05},
                "rationale": "elevated risk",
            }
        },
    }
    decision = at.select_transmission_gear_and_model(
        level="l2",
        role="builder",
        title="Refactor routing module",
        owned_globs=["src/router.py"],
        cfg=_base_cfg(),
        use_jev=True,
        emit_ledger=False,
        opener=_make_jev_opener(payload),
    )
    assert decision.source == "jev_hosted"
    assert decision.gear == "high"
    assert decision.confidence is None or 0.0 <= decision.confidence <= 1.0
    assert "elevated risk" in decision.rationale


def test_banned_models_hard_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-key")
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    cfg = copy.deepcopy(_base_cfg())
    poisoned = ["hydrogen-alpha", "gemini-flash_lite", "claude-opus-4", "gemini-4-neon-xhigh"]
    cfg["gears"]["overdrive"]["models"]["worker"] = list(poisoned)
    cfg["gears"]["overdrive"]["models"]["l2"] = list(poisoned)
    cfg["gears"]["high"]["models"]["worker"] = list(poisoned)

    payload = {
        "model": "jev-1.16.0",
        "answers": {
            "gear": {
                "choice": "overdrive",
                "probabilities": {"eco": 0.0, "cruise": 0.0, "high": 0.1, "overdrive": 0.9},
                "rationale": "critical change",
            }
        },
    }
    for level in ("worker", "l2"):
        decision = at.select_transmission_gear_and_model(
            level=level,
            role="builder",
            title="Critical immutable_rails update",
            owned_globs=["hooks/immutable_rails.py"],
            cfg=cfg,
            use_jev=True,
            emit_ledger=False,
            opener=_make_jev_opener(payload),
        )
        low = decision.selected_model.lower()
        assert "hydrogen" not in low
        assert "flash_lite" not in low
        assert "claude" not in low
        assert "neon-xhigh" not in low
        assert decision.dropped_banned


def test_explicit_pin_allowed_and_banned() -> None:
    cfg = _base_cfg()
    allowed = at.select_transmission_gear_and_model(
        level="l2",
        role="builder",
        title="Add helper parser",
        owned_globs=["src/parser.py"],
        cfg=cfg,
        use_jev=False,
        explicit_model="gemini-4-neon-high",
        emit_ledger=False,
    )
    assert allowed.source == "explicit_pin"
    assert allowed.selected_model == "gemini-4-neon-high"
    assert allowed.clamped is False

    banned = at.select_transmission_gear_and_model(
        level="l2",
        role="builder",
        title="Add helper parser",
        owned_globs=["src/parser.py"],
        cfg=cfg,
        use_jev=False,
        explicit_model="claude-opus-4",
        emit_ledger=False,
    )
    assert banned.source == "explicit_pin"
    assert banned.selected_model != "claude-opus-4"
    assert banned.clamped is True
    assert "claude-opus-4" in banned.dropped_banned


def test_fail_open_on_exception_and_invalid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-key")
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)

    def _boom(req: Any, timeout: float = 1.4) -> Any:  # noqa: ARG001
        raise RuntimeError("network down")

    for bad_opener in (_boom, _make_jev_opener(b"{not valid json")):
        decision = at.select_transmission_gear_and_model(
            level="worker",
            role="builder",
            title="Update helper",
            owned_globs=["src/helper.py"],
            cfg=_base_cfg(),
            use_jev=True,
            emit_ledger=False,
            opener=bad_opener,
        )
        assert decision.source == "deterministic_fallback"
        assert decision.jev_call_id is None


@pytest.mark.skipif(not os.environ.get("JEV_API_KEY"), reason="JEV_API_KEY not set")
def test_live_jev_auto_transmission_smoke() -> None:
    decision = at.select_transmission_gear_and_model(
        level="l2",
        role="builder",
        title="Fix hook security check",
        owned_globs=["hooks/guard.py"],
        use_jev=True,
        emit_ledger=False,
    )
    assert decision.source == "jev_hosted"
    assert decision.jev_call_id
    assert decision.gear in {"eco", "cruise", "high", "overdrive"}
    assert decision.latency_ms < 1500


def test_org_bus_route_model_engages_auto_transmission(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus._paths import load_plugin_script

    org_bus = load_plugin_script("org_bus")

    org_bus.reset_dispatch_policy_state()
    model_high = org_bus.route_model_for_role(
        "l2", "builder", explicit="", requested_gear=None, title="Fix hook guard", owned_globs=["hooks/guard.py"], use_jev=False
    )
    tx_high = org_bus.get_last_dispatch_policy().get("auto_transmission")
    assert tx_high and tx_high["gear"] == "high" and tx_high["selected_model"] == model_high

    org_bus.reset_dispatch_policy_state()
    org_bus.route_model_for_role(
        "l2", "builder", explicit="auto", requested_gear=None, title="Fix README typo", owned_globs=["docs/README.md"], use_jev=False
    )
    tx_eco = org_bus.get_last_dispatch_policy().get("auto_transmission")
    assert tx_eco and tx_eco["gear"] == "eco"

    org_bus.reset_dispatch_policy_state()
    model_pin = org_bus.route_model_for_role(
        "l2", "builder", explicit="gemini-4-neon-high", requested_gear=None, title="Fix hook guard", owned_globs=["hooks/guard.py"], use_jev=False
    )
    assert model_pin == "gemini-4-neon-high"
    assert "auto_transmission" not in org_bus.get_last_dispatch_policy()
