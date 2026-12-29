"""Tests for deterministic Cerebellum Playbook Compiler & Zero-Cost Replayer."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.cul import cerebellum_playbook_compiler as cpc
from fractalpus.cul.cerebellum_playbook_compiler import (
    SCHEMA_VERSION,
    CerebellumPlaybookCompiler,
    CerebellumPlaybookReplayer,
    PlaybookCompilationError,
    PlaybookIntegrityError,
    compile_playbook_from_traces,
    compute_ui_fingerprint,
    replay_playbook,
)


def _public_resolver(_host: str) -> list[str]:
    return ["93.184.216.34"]


def _base_ui_state(*, route: str = "/search", extra_landmark: str | None = None) -> dict[str, Any]:
    landmarks = ["header", "main", "nav"]
    if extra_landmark:
        landmarks.append(extra_landmark)
    return {
        "route": route,
        "landmarks": landmarks,
        "elements": [
            {"selector": "#query", "role": "textbox", "roi_anchor": [0.1, 0.2, 0.3, 0.05]},
            {"selector": "#submit", "role": "button", "roi_anchor": [0.42, 0.2, 0.1, 0.05]},
        ],
        "viewport": {"width": 1280, "height": 720},
    }


def _make_trace(
    *,
    query: str,
    url: str = "https://example.com/search",
    roi_offset: float = 0.0,
    ui_state: dict[str, Any] | None = None,
    success: bool = True,
) -> dict[str, Any]:
    return {
        "success": success,
        "ui_state": ui_state if ui_state is not None else _base_ui_state(),
        "steps": [
            {
                "action": "navigate",
                "selector": "document",
                "url": url,
                "value": "",
                "roi_anchor": [0.0, 0.0, 1.0, 1.0],
                "expected_post_state": {"page_loaded": True},
            },
            {
                "action": "type",
                "selector": "#query",
                "value": query,
                "param_name": "query",
                "roi_anchor": [0.1 + roi_offset, 0.2, 0.3, 0.05],
                "expected_post_state": {"input_focused": True},
            },
            {
                "action": "click",
                "selector": "#submit",
                "value": "Search",
                "roi_anchor": [0.42, 0.2, 0.1, 0.05],
                "expected_post_state": {"results_visible": True},
            },
        ],
    }


class _StubTabController:
    def __init__(self) -> None:
        self.states: dict[str, str] = {}
        self.wall_calls: list[tuple[str, str, str]] = []

    def can_execute_autonomously(self, tab_id: str) -> bool:
        state = self.states.get(tab_id, "AUTONOMOUS")
        return state in {"AUTONOMOUS", "HUMAN_APPROVED"}

    def get_tab_state(self, tab_id: str) -> str:
        return self.states.get(tab_id, "AUTONOMOUS")

    def trigger_hard_wall(self, tab_id: str, *, wall_type: str, reason: str) -> None:
        self.states[tab_id] = f"PAUSED_TIER_B:{wall_type}"
        self.wall_calls.append((tab_id, wall_type, reason))


def test_compile_three_traces_deterministic_zero_cost() -> None:
    traces = [
        _make_trace(query="alpha", roi_offset=0.00),
        _make_trace(query="beta", roi_offset=0.03),
        _make_trace(query="gamma", roi_offset=0.06),
    ]
    compiler = CerebellumPlaybookCompiler()

    pb1 = compiler.compile_from_traces(
        traces, playbook_id="search_flow", min_repeats=3, resolver=_public_resolver
    )
    pb2 = compile_playbook_from_traces(
        traces, playbook_id="search_flow", min_repeats=3, resolver=_public_resolver
    )

    assert pb1.schema_version == SCHEMA_VERSION
    assert pb1.replay_cost_usd == 0.0
    assert pb1.source_trace_count == 3
    assert pb1.provenance_sha256 == pb2.provenance_sha256
    assert pb1.source_trace_digests == pb2.source_trace_digests
    assert pb1.parameter_names == ("query",)
    assert pb1.steps[0].url_template == "https://example.com/search"
    assert pb1.steps[1].value_template == "{{query}}"
    assert pb1.steps[2].value_template == "Search"
    assert pb1.steps[1].roi_anchor == (0.13, 0.2, 0.3, 0.05)
    assert compiler.verify_provenance(pb1) is True


def test_compile_auto_parameterizes_varying_url_and_value() -> None:
    traces = [
        {
            "success": True,
            "ui_state": _base_ui_state(),
            "steps": [
                {
                    "action": "navigate",
                    "selector": "document",
                    "url": f"https://example.com/items/{i}",
                    "value": f"item-{i}",
                    "roi_anchor": [0.1, 0.1, 0.2, 0.2],
                }
            ],
        }
        for i in range(3)
    ]
    pb = compile_playbook_from_traces(
        traces, playbook_id="item_nav", min_repeats=3, resolver=_public_resolver
    )
    assert pb.steps[0].value_template == "{{param_0}}"
    assert pb.steps[0].url_template == "{{url_0}}"
    assert pb.parameter_names == ("param_0", "url_0")


def test_compile_failures_repeats_divergence_fingerprint_roi() -> None:
    compiler = CerebellumPlaybookCompiler()

    # Fewer than min_repeats successful traces (1 is failed).
    with pytest.raises(PlaybookCompilationError, match="Need at least 3"):
        compiler.compile_from_traces(
            [
                _make_trace(query="a"),
                _make_trace(query="b"),
                _make_trace(query="c", success=False),
            ],
            playbook_id="too_few",
            resolver=_public_resolver,
        )

    # Diverging selector sequence.
    diverging = _make_trace(query="c")
    diverging["steps"][2]["selector"] = "#other_button"
    with pytest.raises(PlaybookCompilationError, match="diverges at step 2"):
        compiler.compile_from_traces(
            [_make_trace(query="a"), _make_trace(query="b"), diverging],
            playbook_id="diverge",
            resolver=_public_resolver,
        )

    # Inconsistent base UI fingerprint.
    with pytest.raises(PlaybookCompilationError, match="Inconsistent base UI fingerprints"):
        compiler.compile_from_traces(
            [
                _make_trace(query="a", ui_state=_base_ui_state(route="/a")),
                _make_trace(query="b", ui_state=_base_ui_state(route="/a")),
                _make_trace(query="c", ui_state=_base_ui_state(route="/b")),
            ],
            playbook_id="fp_mismatch",
            resolver=_public_resolver,
        )

    # Out-of-range / NaN / malformed ROI anchors.
    for bad_roi in ([0.1, 0.2, 1.5, 0.1], [0.1, math.nan, 0.2, 0.2], [0.1, 0.2, 0.3]):
        bad = _make_trace(query="c")
        bad["steps"][1]["roi_anchor"] = bad_roi
        with pytest.raises(PlaybookCompilationError, match="roi_anchor"):
            compiler.compile_from_traces(
                [_make_trace(query="a"), _make_trace(query="b"), bad],
                playbook_id="bad_roi",
                resolver=_public_resolver,
            )


def test_serialization_roundtrip_and_tamper_detection() -> None:
    compiler = CerebellumPlaybookCompiler()
    pb = compiler.compile_from_traces(
        [_make_trace(query="a"), _make_trace(query="b"), _make_trace(query="c")],
        playbook_id="roundtrip",
        resolver=_public_resolver,
    )
    raw = compiler.to_json(pb)
    restored = compiler.from_json(raw)
    assert restored == pb

    # Malformed JSON
    with pytest.raises(PlaybookIntegrityError, match="Malformed"):
        compiler.from_json("{not json")

    # Tampered step
    data = json.loads(raw)
    data["steps"][1]["selector"] = "#tampered"
    with pytest.raises(PlaybookIntegrityError, match="provenance"):
        compiler.from_json(json.dumps(data))

    # Tampered cost
    data = json.loads(raw)
    data["replay_cost_usd"] = 0.01
    with pytest.raises(PlaybookIntegrityError, match="replay_cost_usd"):
        compiler.from_json(json.dumps(data))

    # Wrong schema_version
    data = json.loads(raw)
    data["schema_version"] = "OtherVersion"
    with pytest.raises(PlaybookIntegrityError, match="schema_version"):
        compiler.from_json(json.dumps(data))

    # Tampered fingerprint
    data = json.loads(raw)
    data["expected_ui_fingerprint"] = "0" * 64
    with pytest.raises(PlaybookIntegrityError, match="provenance"):
        compiler.from_json(json.dumps(data))


def test_ui_fingerprint_mismatch_aborts_before_step_zero() -> None:
    pb = compile_playbook_from_traces(
        [_make_trace(query="a"), _make_trace(query="b"), _make_trace(query="c")],
        playbook_id="drift_test",
        resolver=_public_resolver,
    )
    executed: list[dict[str, Any]] = []
    outcome = replay_playbook(
        pb,
        params={"query": "hello"},
        current_ui_state=_base_ui_state(extra_landmark="unexpected_modal"),
        resolver=_public_resolver,
        step_executor=lambda step: (executed.append(step) or dict(step["expected_post_state"])),
    )

    assert outcome.status == "fallback_to_vision"
    assert outcome.fallback_to_vision is True
    assert outcome.drift_detected is True
    assert outcome.steps_executed == 0
    assert outcome.replay_cost_usd == 0.0
    assert executed == []


def test_post_action_invariant_mismatch_triggers_fallback_to_vision() -> None:
    pb = compile_playbook_from_traces(
        [_make_trace(query="a"), _make_trace(query="b"), _make_trace(query="c")],
        playbook_id="post_state_test",
        resolver=_public_resolver,
    )

    def _executor(step: dict[str, Any]) -> dict[str, Any]:
        if step["index"] == 1:
            return {"input_focused": False}
        return dict(step["expected_post_state"])

    outcome = CerebellumPlaybookReplayer().replay(
        pb,
        params={"query": "hello"},
        current_ui_state=_base_ui_state(),
        resolver=_public_resolver,
        step_executor=_executor,
    )

    assert outcome.status == "fallback_to_vision"
    assert outcome.fallback_to_vision is True
    assert outcome.drift_detected is True
    assert outcome.steps_executed == 2
    assert outcome.replay_cost_usd == 0.0


def test_ssrf_blocked_at_compile_and_runtime() -> None:
    # Compile-time SSRF block.
    with pytest.raises(PlaybookCompilationError, match="SSRF"):
        compile_playbook_from_traces(
            [
                _make_trace(query="a", url="http://169.254.169.254/latest/meta-data/"),
                _make_trace(query="b", url="http://169.254.169.254/latest/meta-data/"),
                _make_trace(query="c", url="http://169.254.169.254/latest/meta-data/"),
            ],
            playbook_id="ssrf_compile",
        )

    # Compile a playbook with a parameterized URL.
    pb = compile_playbook_from_traces(
        [
            _make_trace(query="a", url="https://example.com/1"),
            _make_trace(query="b", url="https://example.com/2"),
            _make_trace(query="c", url="https://example.com/3"),
        ],
        playbook_id="ssrf_runtime",
        resolver=_public_resolver,
    )

    executed: list[dict[str, Any]] = []

    def _exec(step: dict[str, Any]) -> dict[str, Any]:
        executed.append(step)
        return dict(step["expected_post_state"])

    # Metadata IP blocked at runtime.
    out_meta = replay_playbook(
        pb,
        params={"query": "x", "param_0": "http://169.254.169.254/latest/meta-data/"},
        current_ui_state=_base_ui_state(),
        step_executor=_exec,
    )
    assert out_meta.status == "blocked_ssrf"
    assert out_meta.steps_executed == 0
    assert executed == []

    # file:// scheme blocked at runtime.
    out_file = replay_playbook(
        pb,
        params={"query": "x", "param_0": "file:///etc/passwd"},
        current_ui_state=_base_ui_state(),
        step_executor=_exec,
    )
    assert out_file.status == "blocked_ssrf"
    assert out_file.steps_executed == 0
    assert executed == []

    # Private IP via DNS blocked at runtime.
    private_ip_fixture = ".".join(("10", "0", "0", "5"))
    out_priv = replay_playbook(
        pb,
        params={"query": "x", "param_0": "https://internal.example.test/"},
        current_ui_state=_base_ui_state(),
        resolver=lambda _h: [private_ip_fixture],
        step_executor=_exec,
    )
    assert out_priv.status == "blocked_ssrf"
    assert out_priv.ssrf_violation == "private_ip_blocked"

    # DNS failure fails closed.
    def _failing_resolver(_h: str) -> list[str]:
        raise OSError("dns boom")

    out_dns = replay_playbook(
        pb,
        params={"query": "x", "param_0": "https://nonexistent.example.test/"},
        current_ui_state=_base_ui_state(),
        resolver=_failing_resolver,
        step_executor=_exec,
    )
    assert out_dns.status == "blocked_ssrf"
    assert out_dns.ssrf_violation == "dns_resolution_failed"

    # Loopback blocked by default, allowed when explicitly allowlisted.
    out_lb_blocked = replay_playbook(
        pb,
        params={"query": "x", "param_0": "http://localhost:8080/health"},
        current_ui_state=_base_ui_state(),
        resolver=lambda _h: ["127.0.0.1"],
        step_executor=_exec,
    )
    assert out_lb_blocked.status == "blocked_ssrf"

    out_lb_allowed = replay_playbook(
        pb,
        params={"query": "x", "param_0": "http://localhost:8080/health"},
        current_ui_state=_base_ui_state(),
        allow_loopback_hosts=("localhost",),
        resolver=lambda _h: ["127.0.0.1"],
        step_executor=_exec,
    )
    assert out_lb_allowed.status == "replayed_zero_cost"
    assert out_lb_allowed.steps_executed == 3


def test_hard_wall_pauses_only_target_tab_and_sibling_completes() -> None:
    def _sensitive_trace(item: str) -> dict[str, Any]:
        return {
            "success": True,
            "ui_state": _base_ui_state(route="/checkout"),
            "steps": [
                {
                    "action": "navigate",
                    "selector": "document",
                    "url": "https://example.com/cart",
                    "roi_anchor": [0.0, 0.0, 1.0, 1.0],
                    "expected_post_state": {"loaded": True},
                },
                {
                    "action": "click",
                    "selector": "#checkout-pay-button",
                    "value": item,
                    "param_name": "item",
                    "roi_anchor": [0.5, 0.5, 0.2, 0.1],
                    "expected_post_state": {"paid": True},
                },
            ],
        }

    pb_sensitive = compile_playbook_from_traces(
        [_sensitive_trace("a"), _sensitive_trace("b"), _sensitive_trace("c")],
        playbook_id="checkout_flow",
        resolver=_public_resolver,
    )
    assert pb_sensitive.steps[1].requires_tier_b_pause is True

    pb_safe = compile_playbook_from_traces(
        [_make_trace(query="a"), _make_trace(query="b"), _make_trace(query="c")],
        playbook_id="safe_flow",
        resolver=_public_resolver,
    )

    tab_ctrl = _StubTabController()
    sensitive_exec: list[int] = []
    safe_exec: list[int] = []

    res_target = replay_playbook(
        pb_sensitive,
        params={"item": "widget"},
        current_ui_state=_base_ui_state(route="/checkout"),
        tab_id="tab_pay",
        tab_controller=tab_ctrl,
        resolver=_public_resolver,
        step_executor=lambda s: (sensitive_exec.append(s["index"]) or dict(s["expected_post_state"])),
    )
    assert res_target.status == "paused_tier_b"
    assert res_target.wall_type in ("payment", "payments_billing_spend")
    assert res_target.steps_executed == 1
    assert sensitive_exec == [0]  # sensitive step 1 never executed
    assert len(tab_ctrl.wall_calls) == 1
    assert tab_ctrl.wall_calls[0][0] == "tab_pay"

    res_sibling = replay_playbook(
        pb_safe,
        params={"query": "cats"},
        current_ui_state=_base_ui_state(),
        tab_id="tab_safe",
        tab_controller=tab_ctrl,
        resolver=_public_resolver,
        step_executor=lambda s: (safe_exec.append(s["index"]) or dict(s["expected_post_state"])),
    )
    assert res_sibling.status == "replayed_zero_cost"
    assert res_sibling.steps_executed == 3
    assert safe_exec == [0, 1, 2]

    # Re-calling paused tab aborts immediately without executing any step.
    res_paused_again = replay_playbook(
        pb_sensitive,
        params={"item": "widget"},
        current_ui_state=_base_ui_state(route="/checkout"),
        tab_id="tab_pay",
        tab_controller=tab_ctrl,
        resolver=_public_resolver,
        step_executor=lambda s: (sensitive_exec.append(s["index"]) or dict(s["expected_post_state"])),
    )
    assert res_paused_again.status == "paused_tier_b"
    assert res_paused_again.steps_executed == 0


def test_missing_required_param_triggers_fallback_without_drift() -> None:
    pb = compile_playbook_from_traces(
        [_make_trace(query="a"), _make_trace(query="b"), _make_trace(query="c")],
        playbook_id="missing_param",
        resolver=_public_resolver,
    )
    outcome = replay_playbook(
        pb,
        params={},
        current_ui_state=_base_ui_state(),
        resolver=_public_resolver,
    )
    assert outcome.status == "fallback_to_vision"
    assert outcome.fallback_to_vision is True
    assert outcome.drift_detected is False
    assert outcome.steps_executed == 0
    assert "missing_required_param:query" in outcome.reason


def test_lane1_delegation_honors_object_and_dict_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    @dataclass
    class _SsrfDecision:
        allowed: bool
        reason: str

    @dataclass
    class _WallDecision:
        triggered: bool
        wall_type: str | None = None
        reason: str = ""

    ssrf_calls: list[str] = []
    wall_calls: list[Any] = []

    def _stub_ssrf(url: str, allow_loopback_hosts: Any = (), resolver: Any = None) -> Any:
        ssrf_calls.append(url)
        if "blocked-obj" in url:
            return _SsrfDecision(allowed=False, reason="stub_obj_ssrf_block")
        if "blocked-dict" in url:
            return {"allowed": False, "reason": "stub_dict_ssrf_block"}
        return {"allowed": True, "reason": "ok"}

    def _stub_wall(action: Any) -> Any:
        wall_calls.append(action)
        if isinstance(action, dict) and action.get("value") == "trigger-obj":
            return _WallDecision(triggered=True, wall_type="external_public_comms", reason="obj_wall")
        if isinstance(action, dict) and action.get("value") == "trigger-dict":
            return {"triggered": True, "wall_type": "secret_keystore_access", "reason": "dict_wall"}
        return {"triggered": False}

    stub_mod = SimpleNamespace(check_ssrf_url=_stub_ssrf, check_five_hard_walls=_stub_wall)
    monkeypatch.setattr(cpc, "_load_ssrf_guard_module", lambda: stub_mod)

    pb = compile_playbook_from_traces(
        [
            _make_trace(query="a", url="https://example.com/1"),
            _make_trace(query="b", url="https://example.com/2"),
            _make_trace(query="c", url="https://example.com/3"),
        ],
        playbook_id="delegation_test",
    )
    assert len(ssrf_calls) == 3
    assert len(wall_calls) >= 3

    out_ssrf_obj = replay_playbook(
        pb,
        params={"query": "ok", "param_0": "https://blocked-obj.example/"},
        current_ui_state=_base_ui_state(),
    )
    assert out_ssrf_obj.status == "blocked_ssrf"
    assert out_ssrf_obj.ssrf_violation == "stub_obj_ssrf_block"

    out_ssrf_dict = replay_playbook(
        pb,
        params={"query": "ok", "param_0": "https://blocked-dict.example/"},
        current_ui_state=_base_ui_state(),
    )
    assert out_ssrf_dict.status == "blocked_ssrf"
    assert out_ssrf_dict.ssrf_violation == "stub_dict_ssrf_block"

    out_wall_obj = replay_playbook(
        pb,
        params={"query": "trigger-obj", "param_0": "https://example.com/ok"},
        current_ui_state=_base_ui_state(),
    )
    assert out_wall_obj.status == "paused_tier_b"
    assert out_wall_obj.wall_type == "external_public_comms"

    out_wall_dict = replay_playbook(
        pb,
        params={"query": "trigger-dict", "param_0": "https://example.com/ok"},
        current_ui_state=_base_ui_state(),
    )
    assert out_wall_dict.status == "paused_tier_b"
    assert out_wall_dict.wall_type == "secret_keystore_access"


def test_compute_ui_fingerprint_stability_and_sensitivity() -> None:
    s1 = _base_ui_state()
    s2 = {
        "viewport": {"height": 720, "width": 1280},
        "landmarks": ["nav", "main", "header"],
        "elements": list(reversed(s1["elements"])),
        "route": "/search",
    }
    assert compute_ui_fingerprint(s1) == compute_ui_fingerprint(s2)

    s3 = _base_ui_state(route="/settings")
    assert compute_ui_fingerprint(s1) != compute_ui_fingerprint(s3)
