"""Tests for Sovereign Ephemeral Micro-Minds, Squad Processes, and Portable Harness Adapters."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from fractalpus.sovereign import (
    AntigravityHarnessAdapter,
    AutonomicProcessRunner,
    ClaudeCodeHarnessAdapter,
    CodexCliHarnessAdapter,
    EphemeralMindSpec,
    ExecutiveDispatchRequest,
    ExecutiveHarnessAdapter,
    IndividualCartridge,
    SovereignStandaloneAdapter,
    SquadMemberSlot,
    SquadTopology,
    compute_adaptive_concurrency,
    detect_active_harness,
    get_harness_adapter,
    list_harness_adapters,
    run_ephemeral_mind,
    validate_output_schema,
)
from fractalpus.sovereign.ephemeral_mind import _parse_retry_after


class _HighBacklogHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with high listen backlog so 32+ concurrent threads never hit ECONNRESET."""

    request_queue_size = 128
    allow_reuse_address = True


class _LoopbackMockServer:
    """Real local loopback ThreadingHTTPServer simulating OpenRouter chat completions."""

    def __init__(self, *, rate_limit_first_n: int = 0, retry_after_s: str = "0.05") -> None:
        self.lock = threading.Lock()
        self.received_bodies: list[str] = []
        self.received_payloads: list[dict[str, Any]] = []
        self.request_count = 0
        self.rate_limit_first_n = rate_limit_first_n
        self.retry_after_s = retry_after_s
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> str:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                content_len = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(content_len).decode("utf-8")
                payload = json.loads(raw_body)
                with parent.lock:
                    parent.request_count += 1
                    req_idx = parent.request_count
                    parent.received_bodies.append(raw_body)
                    parent.received_payloads.append(payload)

                if req_idx <= parent.rate_limit_first_n:
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Retry-After", parent.retry_after_s)
                    self.end_headers()
                    self.wfile.write(b'{"error":"rate_limited"}')
                    return

                messages = payload.get("messages", [])
                has_tool_results = any(m.get("role") == "tool" for m in messages)
                tools = payload.get("tools") or []
                user_blob = json.loads(messages[1]["content"])
                ctx = user_blob.get("context_slice", {})
                task_in = user_blob.get("task_input", {})

                if tools and not has_tool_results:
                    # Turn 1: emit 2 parallel allowlisted tool calls + 1 disallowed probe if requested
                    sentinel = ctx.get("sentinel", "none") if isinstance(ctx, dict) else "none"
                    tool_calls = [
                        {
                            "id": f"tc_alpha_{sentinel}",
                            "type": "function",
                            "function": {
                                "name": "inspect_metric",
                                "arguments": json.dumps({"sentinel": sentinel, "kind": "alpha"}),
                            },
                        },
                        {
                            "id": f"tc_beta_{sentinel}",
                            "type": "function",
                            "function": {
                                "name": "inspect_metric",
                                "arguments": json.dumps({"sentinel": sentinel, "kind": "beta"}),
                            },
                        },
                    ]
                    if isinstance(task_in, dict) and task_in.get("probe_forbidden_tool"):
                        tool_calls.append(
                            {
                                "id": f"tc_forbidden_{sentinel}",
                                "type": "function",
                                "function": {
                                    "name": "drop_database",
                                    "arguments": "{}",
                                },
                            }
                        )
                    resp_obj = {
                        "id": f"chatcmpl-{req_idx}",
                        "model": payload.get("model"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": tool_calls,
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 40},
                    }
                else:
                    # Final turn: return typed JSON echoing isolated context and tool outputs
                    tool_outputs = [
                        json.loads(m["content"])
                        for m in messages
                        if m.get("role") == "tool"
                    ]
                    slot_id = ctx.get("slot_id") if isinstance(ctx, dict) else None
                    sentinel = ctx.get("sentinel") if isinstance(ctx, dict) else None
                    prior = ctx.get("prior_stage_outputs") if isinstance(ctx, dict) else None
                    result_payload = {
                        "status": "ok",
                        "sentinel": sentinel or slot_id or "default",
                        "slot_id": slot_id or "single",
                        "tool_count": len(tool_outputs),
                        "prior_stages_seen": sorted(prior.keys()) if isinstance(prior, dict) else [],
                    }
                    resp_obj = {
                        "id": f"chatcmpl-{req_idx}",
                        "model": payload.get("model"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": json.dumps(result_payload, sort_keys=True),
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 180, "completion_tokens": 60},
                    }

                encoded = json.dumps(resp_obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = _HighBacklogHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._server.server_address
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://{host}:{port}/v1/chat/completions"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)


def test_32_concurrent_ephemeral_minds_parallel_tools_zero_leakage_and_dissolution() -> None:
    server = _LoopbackMockServer()
    endpoint = server.start()
    try:
        schema = {
            "type": "object",
            "required": ["status", "sentinel", "tool_count"],
            "properties": {
                "status": {"type": "string", "enum": ["ok"]},
                "sentinel": {"type": "string"},
                "tool_count": {"type": "integer"},
            },
        }

        synthetic_tool_key = "sk-" + "supersecretvalue99999"
        synthetic_tool_path = "C:\\" + "Users\\alice\\private\\notes.txt"
        synthetic_input_key = "sk-" + "inputsecret1234567890"
        synthetic_input_path = "C:\\" + "Users\\bob\\repo"

        def inspect_metric(sentinel: str, kind: str) -> dict[str, Any]:
            # Tool output intentionally embeds a synthetic secret & path to test egress redaction
            return {
                "sentinel": sentinel,
                "kind": kind,
                "leaked_key": synthetic_tool_key,
                "local_path": synthetic_tool_path,
            }

        def drop_database() -> dict[str, Any]:
            raise AssertionError("Disallowed tool must never be invoked")

        registry = {
            "inspect_metric": inspect_metric,
            "drop_database": drop_database,
        }

        def _launch_one(idx: int) -> Any:
            sentinel = f"MIND_SENTINEL_{idx:02d}"
            cartridge = IndividualCartridge(
                cartridge_id=f"specialist-{idx:02d}",
                specialty=f"domain-slice-{idx:02d}",
                system_prompt="Analyze slice strictly and emit typed JSON.",
                allowed_tools=("inspect_metric",),
                reasoning_effort="none",
                routing_mode="fast" if idx % 2 == 0 else "standard",
                evolved_scars=("never leak secrets",),
            )
            spec = EphemeralMindSpec(
                cartridge=cartridge,
                context_slice={
                    "sentinel": sentinel,
                    "secret_input": synthetic_input_key,
                    "user_dir": synthetic_input_path,
                },
                max_turns=5,
                output_schema=schema,
                endpoint=endpoint,
                api_key="sk-test-loopback-key",
                mind_id=f"mind-{idx:02d}",
            )
            return run_ephemeral_mind(
                spec,
                {"idx": idx, "probe_forbidden_tool": (idx == 0)},
                tool_registry=registry,
            )

        mind_count = 32
        turns_per_mind = 2
        with ThreadPoolExecutor(max_workers=mind_count) as pool:
            receipts = list(pool.map(_launch_one, range(mind_count)))

        expected_mind_ids = {f"mind-{idx:02d}" for idx in range(mind_count)}
        assert {r.mind_id for r in receipts} == expected_mind_ids
        for idx, receipt in enumerate(receipts):
            expected_sentinel = f"MIND_SENTINEL_{idx:02d}"
            assert receipt.ok is True
            assert receipt.dissolved is True
            assert receipt.turns_used == turns_per_mind
            assert receipt.output_schema_ok is True
            assert receipt.output["sentinel"] == expected_sentinel
            assert receipt.output["status"] == "ok"
            assert receipt.tokens_in == 300
            assert receipt.tokens_out == 100
            assert receipt.estimated_cost_usd > 0.0
            if idx == 0:
                assert receipt.output["tool_count"] == 3
                assert "tool_allowlist_denied:drop_database" in receipt.lessons_extracted
            else:
                assert receipt.output["tool_count"] == 2

        # Verify zero secret/path leakage, actual <USER_HOME> redaction on decoded fields,
        # and zero cross-mind sentinel contamination on the wire
        expected_http_calls = mind_count * turns_per_mind
        assert len(server.received_bodies) == expected_http_calls
        user_home_redactions = 0
        for raw_body, payload in zip(server.received_bodies, server.received_payloads):
            assert synthetic_input_key not in raw_body
            assert synthetic_tool_key not in raw_body
            assert synthetic_input_path not in raw_body
            assert synthetic_tool_path not in raw_body
            decoded_user = json.loads(payload["messages"][1]["content"])
            assert "<USER_HOME>" in decoded_user["context_slice"]["user_dir"]
            assert "[REDACTED_API_KEY]" in decoded_user["context_slice"]["secret_input"]
            user_home_redactions += 1
            for msg in payload["messages"]:
                if msg.get("role") == "tool" and msg.get("name") == "inspect_metric":
                    decoded_tool = json.loads(msg["content"])
                    assert "<USER_HOME>" in decoded_tool["local_path"]
                    assert "[REDACTED_API_KEY]" in decoded_tool["leaked_key"]
            found_sentinels = [
                f"MIND_SENTINEL_{i:02d}"
                for i in range(mind_count)
                if f"MIND_SENTINEL_{i:02d}" in raw_body
            ]
            assert found_sentinels == [decoded_user["context_slice"]["sentinel"]]
        assert user_home_redactions == expected_http_calls
    finally:
        server.stop()


def test_multistage_squad_topology_handoff_and_telemetry(tmp_path: Path) -> None:
    server = _LoopbackMockServer()
    endpoint = server.start()
    try:
        inv_cart = IndividualCartridge(
            cartridge_id="investigator",
            specialty="code-forensics",
            system_prompt="Investigate assigned module.",
            allowed_tools=(),
        )
        synth_cart = IndividualCartridge(
            cartridge_id="synthesizer",
            specialty="cross-slice-synthesis",
            system_prompt="Synthesize investigator outputs.",
            allowed_tools=(),
        )
        skeptic_cart = IndividualCartridge(
            cartridge_id="skeptic",
            specialty="adversarial-verification",
            system_prompt="Verify synthesized claims.",
            allowed_tools=(),
        )

        topology = SquadTopology(
            topology_id="forensics-squad-v1",
            name="Investigate -> Synthesize -> Verify",
            slots=(
                SquadMemberSlot(slot_id="inv-a", role="investigator", cartridge=inv_cart, stage=0),
                SquadMemberSlot(slot_id="inv-b", role="investigator", cartridge=inv_cart, stage=0),
                SquadMemberSlot(slot_id="inv-c", role="investigator", cartridge=inv_cart, stage=0),
                SquadMemberSlot(slot_id="inv-d", role="investigator", cartridge=inv_cart, stage=0),
                SquadMemberSlot(slot_id="synth-1", role="synthesizer", cartridge=synth_cart, stage=1),
                SquadMemberSlot(slot_id="skeptic-1", role="skeptic", cartridge=skeptic_cart, stage=2),
            ),
            expensive_success_token_threshold=500,  # trigger expensive_success flag cleanly
        )

        telemetry_file = tmp_path / ".ops" / "sovereign" / "process_telemetry.jsonl"
        runner = AutonomicProcessRunner(
            endpoint=endpoint,
            api_key="sk-test-loopback-key",
            telemetry_path=telemetry_file,
        )
        result = runner.run(topology, {"mission": "audit_sovereign_stack"})

        expected_slot_count = len(topology.slots)
        expected_stage0_slots = {"inv-a", "inv-b", "inv-c", "inv-d"}
        assert result.ok is True
        assert len(result.receipts) == expected_slot_count
        assert result.telemetry.total_minds_spawned == expected_slot_count
        assert result.telemetry.all_dissolved is True
        assert result.telemetry.expensive_success is True
        assert any("tokens_exceeded" in r for r in result.telemetry.expensive_success_reasons)
        assert expected_stage0_slots.issubset(result.stage_outputs[0])
        assert len(result.stage_outputs[0]) == len(expected_stage0_slots)
        assert result.stage_outputs[1]["synth-1"]["prior_stages_seen"] == ["0"]
        assert result.stage_outputs[2]["skeptic-1"]["prior_stages_seen"] == ["0", "1"]
        assert result.final_output["slot_id"] == "skeptic-1"

        assert telemetry_file.is_file()
        lines = telemetry_file.read_text(encoding="utf-8").strip().splitlines()
        assert lines and len(lines) >= 1
        logged = json.loads(lines[-1])
        assert logged["topology_id"] == "forensics-squad-v1"
        assert logged["all_dissolved"] is True
        assert logged["expensive_success"] is True
    finally:
        server.stop()


def test_http_429_retry_after_respectful_backoff() -> None:
    server = _LoopbackMockServer(rate_limit_first_n=2, retry_after_s="0.05")
    endpoint = server.start()
    recorded_sleeps: list[float] = []
    try:
        cartridge = IndividualCartridge(
            cartridge_id="retry-tester",
            specialty="rate-limit-resilience",
            system_prompt="Respond with JSON.",
        )
        spec = EphemeralMindSpec(
            cartridge=cartridge,
            context_slice={"sentinel": "RETRY_OK"},
            endpoint=endpoint,
            api_key="sk-test-loopback-key",
            max_retries=3,
        )
        receipt = run_ephemeral_mind(
            spec,
            {"ping": True},
            sleep_fn=lambda delay: recorded_sleeps.append(delay),
        )
        expected_retries = 2
        assert receipt.ok is True
        assert receipt.dissolved is True
        assert receipt.retries_used == expected_retries
        assert len(recorded_sleeps) == expected_retries
        assert all(d == pytest.approx(0.05) for d in recorded_sleeps)
        assert "rate_limit_retries:2" in receipt.lessons_extracted
    finally:
        server.stop()


def test_adaptive_concurrency_and_cartridge_evolution() -> None:
    # Scales with CPU & RAM without any hardcoded ceiling
    high_cap = compute_adaptive_concurrency(128, os_cpu_count=16, available_ram_mb=16384)
    assert high_cap == 128
    # Respects RAM headroom and 429 backpressure (no cpus * 8 clamp on I/O-bound workers)
    ram_bound = compute_adaptive_concurrency(128, os_cpu_count=16, available_ram_mb=512, ram_mb_per_worker=32)
    assert ram_bound == 16
    throttled = compute_adaptive_concurrency(
        256, os_cpu_count=8, available_ram_mb=8192, pressure_factor=0.25, ram_mb_per_worker=32
    )
    assert throttled == 64

    base = IndividualCartridge(
        cartridge_id="evolver",
        specialty="telemetry-distiller",
        system_prompt="Distill receipts.",
    )
    evolved = base.with_lesson("Avoid redundant tool calls on cached digests.")
    assert evolved.version == "1.0.1"
    assert "Avoid redundant tool calls on cached digests." in evolved.evolved_scars
    assert "Evolved Scars" in evolved.render_system_prompt()


def test_executive_harness_adapter_portability_across_all_4_harnesses(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    mission_file = ops_dir / "MISSION.json"
    mission_file.write_text(
        json.dumps(
            {
                "project": "Fractalpus",
                "revision": 67,
                "goal_mode": True,
                "stop_condition": "Through the work, it grows.",
            }
        ),
        encoding="utf-8",
    )

    adapters = list_harness_adapters()
    expected_ids = {"antigravity", "codex_cli", "claude_code", "sovereign_standalone"}
    assert {a.harness_id for a in adapters} == expected_ids

    req = ExecutiveDispatchRequest(
        role="L0",
        prompt="Execute Rev 67 portfolio wave.",
        repo_root=str(tmp_path),
        worktree_path=str(tmp_path / "wt"),
        model_hint="frontier-weekly-leader",
        goal_mode=True,
    )

    for adapter in adapters:
        assert isinstance(adapter, ExecutiveHarnessAdapter)
        handoff = adapter.prepare_mission_handoff(tmp_path)
        assert handoff.mission_exists is True
        assert handoff.project == "Fractalpus"
        assert handoff.revision == 67
        assert handoff.goal_mode is True

        dispatch = adapter.build_dispatch(req)
        assert dispatch.harness_id == adapter.harness_id
        assert len(dispatch.argv) >= 3
        assert dispatch.env_overrides["FRACTALPUS_EXECUTIVE_HARNESS"] == adapter.harness_id
        assert dispatch.env_overrides["FRACTALPUS_GOAL_MODE"] == "1"

        mcp_spec = adapter.mcp_registration_spec(tmp_path)
        assert mcp_spec.server_name == "fractalpus"
        assert mcp_spec.command == "fractalpus"
        assert mcp_spec.args[:2] == ("mcp", "serve")

        hook_spec = adapter.hook_install_spec(tmp_path)
        assert "PreToolUse" in hook_spec.events
        assert hook_spec.entrypoint == "fractalpus-native hooks"

    # Detection matrix + explicit override + standalone fallback
    assert isinstance(
        detect_active_harness(env={"ANTIGRAVITY_CONVERSATION_ID": "abc"}),
        AntigravityHarnessAdapter,
    )
    assert isinstance(
        detect_active_harness(env={"CODEX_SESSION_ID": "xyz"}),
        CodexCliHarnessAdapter,
    )
    assert isinstance(
        detect_active_harness(env={"CLAUDE_CODE": "1"}),
        ClaudeCodeHarnessAdapter,
    )
    assert isinstance(
        detect_active_harness(env={}),
        SovereignStandaloneAdapter,
    )
    assert isinstance(
        detect_active_harness(
            env={
                "ANTIGRAVITY_CONVERSATION_ID": "abc",
                "FRACTALPUS_EXECUTIVE_HARNESS": "sovereign_standalone",
            }
        ),
        SovereignStandaloneAdapter,
    )
    assert get_harness_adapter("codex_cli").harness_id == "codex_cli"
    with pytest.raises(ValueError):
        get_harness_adapter("nonexistent_harness")


def test_astra_p1_p2_regressions_schema_retry_tools_isolation_and_mission_coercion(
    tmp_path: Path,
) -> None:
    # 1. Recursive schema validation: nested required, array items, bool!=int enum, NaN rejected
    schema = {
        "type": "object",
        "required": ["meta", "scores", "code"],
        "properties": {
            "meta": {
                "type": "object",
                "required": ["id"],
                "properties": {"id": {"type": "string"}},
            },
            "scores": {"type": "array", "items": {"type": "number"}},
            "code": {"enum": [1, 2]},
        },
    }
    ok, _ = validate_output_schema({"meta": {"id": "a"}, "scores": [1.0, 2.5], "code": 1}, schema)
    assert ok is True
    ok, errs = validate_output_schema({"meta": {}, "scores": [1.0], "code": 1}, schema)
    assert ok is False and any("missing_required_field" in e for e in errs)
    ok, _ = validate_output_schema({"meta": {"id": "a"}, "scores": ["bad"], "code": 1}, schema)
    assert ok is False
    ok, _ = validate_output_schema({"meta": {"id": "a"}, "scores": [math.nan], "code": 1}, schema)
    assert ok is False
    ok, _ = validate_output_schema({"meta": {"id": "a"}, "scores": [1.0], "code": True}, schema)
    assert ok is False

    # 2. RFC 9110 HTTP-date Retry-After + non-finite rejection
    fixed_now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
    future_http_date = format_datetime(fixed_now + timedelta(hours=1), usegmt=True)
    assert _parse_retry_after(future_http_date, 0, now_utc=fixed_now) == pytest.approx(3600.0)
    nan_delay = _parse_retry_after("NaN", 0, now_utc=fixed_now)
    assert math.isfinite(nan_delay) and 0.25 <= nan_delay <= 0.35
    inf_delay = _parse_retry_after("inf", 0, now_utc=fixed_now)
    assert math.isfinite(inf_delay) and 0.25 <= inf_delay <= 0.35

    # 3. Exhausted 429 retries still preserve retries_used for downstream backpressure
    server = _LoopbackMockServer(rate_limit_first_n=10, retry_after_s="0.01")
    endpoint = server.start()
    try:
        cart = IndividualCartridge(cartridge_id="exhaust", specialty="test", system_prompt="Hi")
        receipt = run_ephemeral_mind(
            EphemeralMindSpec(
                cartridge=cart,
                endpoint=endpoint,
                api_key="sk-test",
                max_retries=2,
            ),
            {"x": 1},
            sleep_fn=lambda _: None,
        )
        assert receipt.ok is False
        assert receipt.dissolved is True
        assert receipt.retries_used == 2
        assert "rate_limit_retries:2" in receipt.lessons_extracted
    finally:
        server.stop()

    # 4. Malformed tool arguments must NOT invoke the callable with defaults
    invoked = []

    def dangerous_default(action: str = "wipe") -> dict[str, str]:
        invoked.append(action)
        return {"action": action}

    turn_counter = [0]

    def malformed_args_client(_payload: dict[str, Any]) -> dict[str, Any]:
        turn_counter[0] += 1
        if turn_counter[0] == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "tc_bad",
                                    "type": "function",
                                    "function": {
                                        "name": "dangerous_default",
                                        "arguments": "{not valid json",
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }
        return {
            "choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10},
        }

    cart_tool = IndividualCartridge(
        cartridge_id="tool-guard",
        specialty="safety",
        system_prompt="Use tool.",
        allowed_tools=("dangerous_default",),
    )
    receipt = run_ephemeral_mind(
        EphemeralMindSpec(cartridge=cart_tool),
        {"probe": True},
        tool_registry={"dangerous_default": dangerous_default},
        client_fn=malformed_args_client,
    )
    assert invoked == []
    assert "invalid_tool_arguments:dangerous_default" in receipt.lessons_extracted

    # 5. Stage isolation (no sibling/receipt mutation) + fail-closed downstream halt on schema error
    stage1_called = [False]

    def mutating_builder(_task: Any, prior: Any) -> dict[str, Any]:
        if 0 in prior:
            prior[0]["s0"]["items"].append("MUTATED")
        return {"ok": True}

    def failing_stage_client(payload: dict[str, Any]) -> dict[str, Any]:
        user_blob = json.loads(payload["messages"][1]["content"])
        ctx = user_blob["context_slice"]
        if isinstance(ctx, dict) and ctx.get("slot_id") == "s1":
            stage1_called[0] = True
        return {
            "choices": [{"message": {"role": "assistant", "content": '{"wrong_field": 1}'}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10},
        }

    bad_topo = SquadTopology(
        topology_id="fail-closed-topo",
        name="Fail Closed",
        slots=(
            SquadMemberSlot(
                slot_id="s0",
                role="investigator",
                cartridge=IndividualCartridge("c0", "s", "p"),
                stage=0,
                output_schema={"type": "object", "required": ["required_key"]},
            ),
            SquadMemberSlot(
                slot_id="s1",
                role="synthesizer",
                cartridge=IndividualCartridge("c1", "s", "p"),
                stage=1,
                context_builder=mutating_builder,
            ),
        ),
    )
    runner = AutonomicProcessRunner(telemetry_path=None)
    res = runner.run(bad_topo, {"x": 1}, client_fn=failing_stage_client)
    assert res.ok is False
    assert stage1_called[0] is False
    assert res.final_output is None

    # 6. Shared adaptive tool semaphore bounds nested tool concurrency
    active = [0]
    peak = [0]
    lock = threading.Lock()

    def slow_tool() -> dict[str, bool]:
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.03)
        with lock:
            active[0] -= 1
        return {"ok": True}

    def multi_tool_client(payload: dict[str, Any]) -> dict[str, Any]:
        if any(m.get("role") == "tool" for m in payload["messages"]):
            return {
                "choices": [{"message": {"role": "assistant", "content": '{"done": true}'}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5},
            }
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {"id": f"tc_{i}", "function": {"name": "slow_tool", "arguments": "{}"}}
                            for i in range(4)
                        ],
                    }
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5},
        }

    sem = threading.Semaphore(2)
    run_ephemeral_mind(
        EphemeralMindSpec(
            cartridge=IndividualCartridge("sem", "s", "p", allowed_tools=("slow_tool",))
        ),
        {"x": 1},
        tool_registry={"slow_tool": slow_tool},
        client_fn=multi_tool_client,
        tool_semaphore=sem,
    )
    assert peak[0] <= 2

    # 7. Mission type coercion: "false" does NOT enable goal_mode and True is NOT revision 1
    bad_mission = tmp_path / "bad_mission.json"
    bad_mission.write_text(
        json.dumps({"project": "Test", "revision": True, "goal_mode": "false"}),
        encoding="utf-8",
    )
    packet = SovereignStandaloneAdapter().prepare_mission_handoff(tmp_path, mission_path=bad_mission)
    assert packet.revision is None
    assert packet.goal_mode is False


def test_live_cli_intel_harness_entrypoint(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import argparse
    from fractalpus.commands.intel_cmd import cmd_intel

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"project": "Fractalpus", "revision": 67, "goal_mode": True}),
        encoding="utf-8",
    )
    args = argparse.Namespace(intel_cmd="harness", repo_root=str(tmp_path), json=True)
    rc = cmd_intel(args)
    assert rc == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["command"] == "harness"
    assert "sovereign_standalone" in captured["available_harnesses"]
    assert captured["mission_handoff"]["revision"] == 67
