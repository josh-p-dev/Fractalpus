"""Falsifiable acceptance tests for the Fractalpus Live Swarm Cockpit.

Uses Python 3.10+ stdlib + ``pytest`` only (no ``pytest-asyncio`` required;
all async tests execute via ``asyncio.run(...)``).
"""

from __future__ import annotations

import asyncio
import gzip
import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any

import pytest

from fractalpus.cockpit.anomaly import CockpitAnomalyMonitor
from fractalpus.cockpit.controls import ControlPlane
from fractalpus.cockpit.event_bus import (
    ActorContext,
    EventBus,
    SwarmEvent,
    actor_context,
    format_sse_frame,
)
from fractalpus.cockpit.server import CockpitServer, SECURITY_HEADERS
from fractalpus.cockpit.state_index import StateIndex
from fractalpus.cockpit.static_ui import (
    get_cockpit_bundle_gzip,
    render_cockpit_html,
)
from fractalpus.rsi.anomaly_and_synthesis import (
    AdaptiveAnomalyDetector,
    ProposalSynthesizer,
    validate_identifier,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _snapshot_tree(root: Path) -> set[str]:
    if not root.exists():
        return set()
    return {
        str(p.relative_to(root))
        for p in root.rglob("*")
        if p.is_file()
    }


def _parse_http_response(raw: bytes) -> tuple[int, dict[str, str], bytes]:
    header_blob, sep, body = raw.partition(b"\r\n\r\n")
    assert sep == b"\r\n\r\n", f"Malformed HTTP response (no header terminator): {raw[:200]!r}"
    lines = header_blob.decode("latin-1").split("\r\n")
    status_parts = lines[0].split(" ", 2)
    status_code = int(status_parts[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status_code, headers, body


def _assert_security_headers(headers: dict[str, str]) -> None:
    lowered = {k.lower(): v for k, v in headers.items()}
    for key, expected in SECURITY_HEADERS.items():
        actual = lowered.get(key.lower())
        assert actual == expected, f"Header {key}: expected {expected!r}, got {actual!r}"


async def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection("127.0.0.1", port),
        timeout=timeout,
    )
    try:
        req_headers: dict[str, str] = {
            "Host": f"127.0.0.1:{port}",
            "Connection": "close",
        }
        if body:
            req_headers["Content-Length"] = str(len(body))
            req_headers.setdefault("Content-Type", "application/json")
        if headers:
            req_headers.update(headers)

        lines = [f"{method} {path} HTTP/1.1"]
        for k, v in req_headers.items():
            lines.append(f"{k}: {v}")
        raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body
        writer.write(raw_req)
        await writer.drain()

        data = await asyncio.wait_for(reader.read(), timeout=timeout)
        return _parse_http_response(data)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def _read_sse_frames(
    port: int,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    min_events: int = 1,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], list[dict[str, Any]]]:
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection("127.0.0.1", port),
        timeout=timeout,
    )
    try:
        req_headers: dict[str, str] = {
            "Host": f"127.0.0.1:{port}",
            "Accept": "text/event-stream",
            "Connection": "close",
        }
        if headers:
            req_headers.update(headers)
        lines = [f"GET {path} HTTP/1.1"]
        for k, v in req_headers.items():
            lines.append(f"{k}: {v}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        await writer.drain()

        header_buf = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
        status_code, resp_headers, _ = _parse_http_response(header_buf)

        frames: list[dict[str, Any]] = []
        deadline = time.monotonic() + timeout
        buf = b""
        while len(frames) < min_events:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            chunk = await asyncio.wait_for(reader.read(4096), timeout=remaining)
            if not chunk:
                break
            buf += chunk
            while b"\n\n" in buf:
                raw_block, buf = buf.split(b"\n\n", 1)
                text = raw_block.decode("utf-8", errors="replace")
                if not text.strip() or text.lstrip().startswith(":"):
                    continue
                frame: dict[str, Any] = {}
                for line in text.splitlines():
                    if line.startswith("id:"):
                        frame["id"] = int(line[3:].strip())
                    elif line.startswith("event:"):
                        frame["event"] = line[6:].strip()
                    elif line.startswith("data:"):
                        raw_data = line[5:].strip()
                        try:
                            frame["data"] = json.loads(raw_data)
                        except json.JSONDecodeError:
                            frame["data"] = raw_data
                if frame:
                    frames.append(frame)
        return status_code, resp_headers, frames
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 1. Backpressure and slow consumer isolation
# ---------------------------------------------------------------------------


def test_backpressure_and_slow_consumer(tmp_path: Path) -> None:
    async def run() -> None:
        bus = EventBus(
            tmp_path / "ledger.jsonl",
            fsync_every_lines=64,
            fsync_interval_s=0.5,
            client_queue_maxsize=256,
            rotate_gzip=False,
        )
        await bus.start()
        try:
            fast_sub = bus.subscribe(maxsize=4096)
            slow_sub = bus.subscribe(maxsize=32)

            total = 2600
            emit_ms: list[float] = []
            with actor_context(
                ActorContext(
                    actor_id="burst-writer",
                    level="L3",
                    role="worker",
                    lane_id="lane-burst",
                    task_id="task-burst",
                )
            ):
                for i in range(total):
                    t0 = time.perf_counter()
                    await bus.emit("burst.tick", {"seq": i}, cost_usd=0.0)
                    emit_ms.append((time.perf_counter() - t0) * 1000.0)

            p99_ms = _percentile(emit_ms, 99.0)
            assert p99_ms < 5.0, f"Writer emit p99 too high: {p99_ms:.3f} ms"

            # Fast subscriber receives 100% of events in order, 0 dropped.
            assert fast_sub.dropped_count == 0
            received_seqs: list[int] = []
            for _ in range(total):
                frame = await fast_sub.next_frame(timeout=2.0)
                assert frame["event"] == "burst.tick"
                received_seqs.append(frame["data"]["payload"]["seq"])
            assert received_seqs == list(range(total))

            # Stalled slow subscriber receives an overflow frame with dropped_count > 0.
            overflow_frame = await slow_sub.next_frame(timeout=2.0)
            assert overflow_frame["event"] == "overflow"
            assert overflow_frame["dropped_count"] > 0
            assert overflow_frame["total_dropped"] >= overflow_frame["dropped_count"]

            sse_bytes = format_sse_frame(overflow_frame)
            sse_text = sse_bytes.decode("utf-8")
            assert "event: overflow\n" in sse_text
            assert sse_text.endswith("\n\n")
            data_line = next(
                line for line in sse_text.splitlines() if line.startswith("data: ")
            )
            parsed_data = json.loads(data_line[6:])
            assert parsed_data["dropped_count"] == overflow_frame["dropped_count"]
        finally:
            await bus.stop()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. Inode rotation, replay, corruption recovery, and null-vs-0 cost semantics
# ---------------------------------------------------------------------------


def test_inode_rotation_replay_and_cost_semantics(tmp_path: Path) -> None:
    async def run() -> None:
        ledger = tmp_path / "events.jsonl"
        bus = EventBus(
            ledger,
            fsync_every_lines=5,
            fsync_interval_s=0.1,
            rotate_gzip=True,
        )
        index = StateIndex(tmp_path / "state.db")
        await bus.start()
        try:
            ctx = ActorContext(
                actor_id="rot-actor",
                level="L2",
                role="coordinator",
                lane_id="lane-rot",
                task_id="task-rot",
            )
            with actor_context(ctx):
                # Emit initial batch mixing None (unmeasured), 0.0 (verified free), and positive cost
                first_batch: list[SwarmEvent] = []
                for i in range(15):
                    cost: float | None
                    if i % 3 == 0:
                        cost = None
                    elif i % 3 == 1:
                        cost = 0.0
                    else:
                        cost = 0.25
                    ev = await bus.emit("rot.event", {"i": i}, cost_usd=cost)
                    first_batch.append(ev)

                # Start tailer before rotation
                tailed: list[SwarmEvent] = []

                async def consume_tail() -> None:
                    async for ev in bus.tail_ledger(last_event_id=0, poll_interval_s=0.01):
                        tailed.append(ev)
                        if len(tailed) >= 30:
                            break

                tail_task = asyncio.create_task(consume_tail())
                # Give tailer a moment to consume initial batch
                await asyncio.sleep(0.08)

                archive_path = await bus.rotate_ledger()
                assert archive_path.exists()

                # Emit second batch after rotation
                second_batch: list[SwarmEvent] = []
                for i in range(15, 30):
                    cost = None if i % 3 == 0 else (0.0 if i % 3 == 1 else 0.5)
                    ev = await bus.emit("rot.event", {"i": i}, cost_usd=cost)
                    second_batch.append(ev)

                await asyncio.wait_for(tail_task, timeout=5.0)
                tailed_ids = [ev.event_id for ev in tailed]
                expected_ids = [ev.event_id for ev in first_batch + second_batch]
                assert tailed_ids == expected_ids
                assert len(set(tailed_ids)) == len(tailed_ids)

                # Resume via subscribe(last_event_id=...) across rotation boundary
                resume_from = first_batch[7].event_id
                sub = bus.subscribe(last_event_id=resume_from, maxsize=256)
                resumed_ids: list[int] = []
                expected_resume_ids = [e for e in expected_ids if e > resume_from]
                for _ in range(len(expected_resume_ids)):
                    frame = await sub.next_frame(timeout=2.0)
                    resumed_ids.append(int(frame["id"]))
                bus.unsubscribe(sub)
                assert resumed_ids == expected_resume_ids
                assert len(set(resumed_ids)) == len(resumed_ids)

            # Stop and inject corrupt/truncated JSON line into active ledger
            await bus.stop()
            with open(ledger, "ab") as fh:
                fh.write(b'{"event_id": 99999, "broken_trunc\n')
                fh.write(b"not-json-at-all\n")

            # Restart and read back: valid events preserved, corrupt lines skipped cleanly
            bus2 = EventBus(ledger, rotate_gzip=True)
            await bus2.start()
            try:
                recovered = bus2.read_events_since(0)
                assert [ev.event_id for ev in recovered] == expected_ids

                # Verify explicit null vs 0.0 round-trip via ledger + StateIndex
                assert recovered[0].cost_usd is None
                assert recovered[1].cost_usd == 0.0
                assert type(recovered[1].cost_usd) is float
                assert recovered[2].cost_usd == 0.25

                raw_lines = [
                    line for line in ledger.read_text(encoding="utf-8").splitlines()
                    if line.startswith('{"event_id":') and "broken_trunc" not in line
                ]
                parsed_tail = [json.loads(line) for line in raw_lines]
                # Event index 15 (i=15) -> 15 % 3 == 0 -> null; i=16 -> 0.0
                assert parsed_tail[0]["cost_usd"] is None
                assert parsed_tail[1]["cost_usd"] == 0.0

                inserted = index.ingest_batch(recovered)
                assert inserted == 30
                vitals = index.get_vitals()
                assert vitals["total_events"] == 30
                assert vitals["unmeasured_cost_events"] == 10
                assert vitals["zero_cost_events"] == 10
                assert vitals["measured_cost_usd"] == pytest.approx(5 * 0.25 + 5 * 0.5)

                # Reject bool cost_usd in SwarmEvent, EventBus.emit, and StateIndex
                for bad_bool in (True, False):
                    with pytest.raises(TypeError):
                        SwarmEvent(
                            event_id=9001,
                            timestamp=time.time(),
                            event_type="bad.cost",
                            actor_id="a",
                            level="L3",
                            role="worker",
                            lane_id="l",
                            task_id="t",
                            correlation_id="c",
                            correlation_kind="direct",
                            cost_usd=bad_bool,  # type: ignore[arg-type]
                            status="ok",
                        )
                    with pytest.raises(TypeError):
                        await bus2.emit("bad.cost", cost_usd=bad_bool)  # type: ignore[arg-type]
                    with pytest.raises(TypeError):
                        index.ingest_event(
                            {
                                "event_id": 9002,
                                "timestamp": time.time(),
                                "event_type": "bad.cost",
                                "cost_usd": bad_bool,
                            }
                        )
            finally:
                await bus2.stop()
        finally:
            index.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Concurrent ContextVar attribution isolation
# ---------------------------------------------------------------------------


def test_concurrent_attribution_isolation(tmp_path: Path) -> None:
    async def run() -> None:
        bus = EventBus(
            tmp_path / "attr.jsonl",
            fsync_every_lines=256,
            fsync_interval_s=1.0,
            rotate_gzip=False,
        )
        await bus.start()
        try:
            num_tasks = 64
            total_events = 10_000
            base_count, remainder = divmod(total_events, num_tasks)

            async def worker(idx: int, count: int) -> list[SwarmEvent]:
                actor_id = f"actor-{idx:02d}"
                lane_id = f"lane-{idx:02d}"
                task_id = f"task-{idx:02d}"
                corr_id = f"corr-{idx:02d}"
                ctx = ActorContext(
                    actor_id=actor_id,
                    level=f"L{idx % 4}",
                    role="worker",
                    lane_id=lane_id,
                    task_id=task_id,
                    correlation_id=corr_id,
                    correlation_kind="direct" if idx % 2 == 0 else "inferred",
                )
                emitted: list[SwarmEvent] = []
                with actor_context(ctx):
                    for step in range(count):
                        await asyncio.sleep(0)
                        ev = await bus.emit(
                            "attr.work",
                            {"expected_actor": actor_id, "step": step},
                            cost_usd=0.0,
                        )
                        emitted.append(ev)
                return emitted

            tasks = [
                asyncio.create_task(worker(i, base_count + (1 if i < remainder else 0)))
                for i in range(num_tasks)
            ]
            results = await asyncio.gather(*tasks)
            await bus.stop()

            all_emitted = [ev for group in results for ev in group]
            assert len(all_emitted) == total_events

            leaks = 0
            for ev in all_emitted:
                expected = ev.payload["expected_actor"]
                expected_suffix = expected.split("-", 1)[1]
                if (
                    ev.actor_id != expected
                    or ev.lane_id != f"lane-{expected_suffix}"
                    or ev.task_id != f"task-{expected_suffix}"
                    or ev.correlation_id != f"corr-{expected_suffix}"
                ):
                    leaks += 1
            assert leaks == 0

            persisted = bus.read_events_since(0)
            assert len(persisted) == total_events
            persisted_leaks = sum(
                1 for ev in persisted if ev.actor_id != ev.payload["expected_actor"]
            )
            assert persisted_leaks == 0
        finally:
            await bus.stop()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. Rollback 409 guard, loopback 403 security, and live HTTP/SSE routes
# ---------------------------------------------------------------------------


def test_rollback_409_and_loopback_403_and_live_http(tmp_path: Path) -> None:
    async def run() -> None:
        bus = EventBus(tmp_path / "http_events.jsonl", rotate_gzip=False)
        index = StateIndex(tmp_path / "http_state.db")
        controls = ControlPlane(tmp_path / "controls", event_bus=bus, state_index=index)
        monitor = CockpitAnomalyMonitor(
            detector=AdaptiveAnomalyDetector(
                warmup_min_samples=100,
                min_count_floor=3,
                fallback_rate_threshold=5,
            ),
            synthesizer=ProposalSynthesizer(tmp_path),
            auto_synthesize=True,
        )

        # Host binding validation: non-loopback must raise ValueError
        with pytest.raises(ValueError):
            CockpitServer(bus, index, controls, monitor, host="0.0.0.0", port=0)

        await bus.start()
        server = CockpitServer(bus, index, controls, monitor, host="127.0.0.1", port=0)
        try:
            # Spoofed forwarded headers from non-loopback peer -> 403
            status, sec_hdrs, _ = await server.handle_raw_request(
                "GET",
                "/api/vitals",
                headers={
                    "Host": "127.0.0.1:8080",
                    "X-Forwarded-For": "127.0.0.1",
                    "Forwarded": "for=127.0.0.1",
                    "X-Real-IP": "127.0.0.1",
                },
                peer_ip="203.0.113.10",
            )
            assert status == 403
            _assert_security_headers(sec_hdrs)

            # Missing Host header -> 403
            status, sec_hdrs, _ = await server.handle_raw_request(
                "GET",
                "/api/vitals",
                headers={},
                peer_ip="127.0.0.1",
            )
            assert status == 403
            _assert_security_headers(sec_hdrs)

            # External Host header -> 403
            status, sec_hdrs, _ = await server.handle_raw_request(
                "GET",
                "/api/vitals",
                headers={"Host": "evil.example"},
                peer_ip="127.0.0.1",
            )
            assert status == 403
            _assert_security_headers(sec_hdrs)

            # Cross-origin Origin header -> 403
            status, sec_hdrs, _ = await server.handle_raw_request(
                "GET",
                "/api/vitals",
                headers={
                    "Host": "127.0.0.1:8080",
                    "Origin": "https://evil.example",
                },
                peer_ip="127.0.0.1",
            )
            assert status == 403
            _assert_security_headers(sec_hdrs)

            # Seed events & lane data
            ev1 = await bus.emit(
                "lane.start",
                {"msg": "first"},
                cost_usd=0.0,
                actor=ActorContext("a1", "L1", "lead", "lane-1", "t-1", "c-1", "direct"),
            )
            ev2 = await bus.emit(
                "lane.step",
                {"msg": "second"},
                cost_usd=None,
                actor=ActorContext("a2", "L2", "coord", "lane-2", "t-2", "c-2", "inferred"),
            )
            index.ingest_batch([ev1, ev2])

            # Start live loopback TCP server
            host, port = await server.start()
            assert host == "127.0.0.1"
            assert port > 0

            # GET / plain
            st, hdrs, body = await _http_request(port, "GET", "/")
            assert st == 200
            _assert_security_headers(hdrs)
            assert "text/html" in hdrs.get("content-type", "")
            assert b"<!DOCTYPE html>" in body or b"<!doctype html>" in body.lower()

            # GET / gzip
            st, hdrs, body = await _http_request(
                port, "GET", "/", headers={"Accept-Encoding": "gzip"}
            )
            assert st == 200
            _assert_security_headers(hdrs)
            assert hdrs.get("content-encoding") == "gzip"
            assert gzip.decompress(body).decode("utf-8") == render_cockpit_html()

            # GET /api/vitals
            st, hdrs, body = await _http_request(port, "GET", "/api/vitals")
            assert st == 200
            _assert_security_headers(hdrs)
            vitals = json.loads(body)
            assert vitals["total_events"] == 2
            assert vitals["zero_cost_events"] == 1
            assert vitals["unmeasured_cost_events"] == 1

            # GET /api/lanes
            st, hdrs, body = await _http_request(port, "GET", "/api/lanes?level=L1")
            assert st == 200
            _assert_security_headers(hdrs)
            lanes = json.loads(body)
            assert len(lanes) == 1
            assert lanes[0]["lane_id"] == "lane-1"

            # GET /api/events (SSE stream + Last-Event-ID resume)
            st, hdrs, frames = await _read_sse_frames(
                port,
                "/api/events",
                headers={"Last-Event-ID": str(ev1.event_id)},
                min_events=1,
            )
            assert st == 200
            _assert_security_headers(hdrs)
            assert "text/event-stream" in hdrs.get("content-type", "")
            assert len(frames) == 1
            assert frames[0]["id"] == ev2.event_id
            assert frames[0]["event"] == "lane.step"

            # GET /api/anomalies
            st, hdrs, body = await _http_request(port, "GET", "/api/anomalies")
            assert st == 200
            _assert_security_headers(hdrs)
            anomalies = json.loads(body)
            assert "status" in anomalies
            assert "alerts" in anomalies
            assert "proposals" in anomalies

            # POST /api/control/kill (trigger + clear)
            st, hdrs, body = await _http_request(
                port,
                "POST",
                "/api/control/kill",
                body=json.dumps({"reason": "drill", "actor": "tester"}).encode("utf-8"),
            )
            assert st == 200
            _assert_security_headers(hdrs)
            assert json.loads(body)["active"] is True
            assert controls.is_killed() is True

            st, hdrs, body = await _http_request(
                port,
                "POST",
                "/api/control/kill",
                body=json.dumps({"action": "clear"}).encode("utf-8"),
            )
            assert st == 200
            _assert_security_headers(hdrs)
            assert json.loads(body)["active"] is False
            assert controls.is_killed() is False

            # POST /api/control/throttle (valid + 400 invalid)
            st, hdrs, body = await _http_request(
                port,
                "POST",
                "/api/control/throttle",
                body=json.dumps({"max_concurrency": 6, "effort_level": "medium"}).encode("utf-8"),
            )
            assert st == 200
            _assert_security_headers(hdrs)
            throttle = json.loads(body)
            assert throttle["max_concurrency"] == 6
            assert throttle["effort_level"] == "medium"

            st, hdrs, _ = await _http_request(
                port,
                "POST",
                "/api/control/throttle",
                body=json.dumps({"max_concurrency": 0, "effort_level": "invalid"}).encode("utf-8"),
            )
            assert st == 400
            _assert_security_headers(hdrs)

            # POST/GET /api/control/directive
            st, hdrs, body = await _http_request(
                port,
                "POST",
                "/api/control/directive",
                body=json.dumps(
                    {"text": "pause lane-2", "target_lane": "lane-2", "priority": "high"}
                ).encode("utf-8"),
            )
            assert st == 200
            _assert_security_headers(hdrs)
            created = json.loads(body)
            assert created["text"] == "pause lane-2"

            st, hdrs, body = await _http_request(port, "GET", "/api/control/directive")
            assert st == 200
            _assert_security_headers(hdrs)
            directives = json.loads(body)["directives"]
            assert any(d["id"] == created["id"] for d in directives)

            # Two-phase rollback: 409 Conflict with active worker lease, zero rollbacks.jsonl
            target_a = tmp_path / "a.py"
            target_b = tmp_path / "b.py"
            target_a.write_text("alpha-v1\n", encoding="utf-8")
            target_b.write_text("beta-v1\n", encoding="utf-8")
            controls.register_checkpoint("cp-1", [str(target_a), str(target_b)])
            target_a.write_text("alpha-v2\n", encoding="utf-8")
            target_b.write_text("beta-v2\n", encoding="utf-8")
            controls.acquire_lease("worker-1", "lane-1", ttl_s=120.0)

            st, hdrs, body = await _http_request(
                port,
                "POST",
                "/api/control/rollback/preview",
                body=json.dumps({"target_checkpoint": "cp-1"}).encode("utf-8"),
            )
            assert st == 200
            _assert_security_headers(hdrs)
            preview = json.loads(body)
            assert preview["can_apply"] is False
            token = preview["preview_token"]

            st, hdrs, body = await _http_request(
                port,
                "POST",
                "/api/control/rollback/apply",
                body=json.dumps(
                    {"target_checkpoint": "cp-1", "preview_token": token}
                ).encode("utf-8"),
            )
            assert st == 409
            _assert_security_headers(hdrs)
            conflict = json.loads(body)
            assert conflict["mutated"] is False
            assert target_a.read_text(encoding="utf-8") == "alpha-v2\n"
            assert not (tmp_path / "controls" / "rollbacks.jsonl").exists()

            # Release lease -> 200 mutated=True and files restored to checkpoint bytes
            assert controls.release_lease("worker-1") is True
            st, hdrs, body = await _http_request(
                port,
                "POST",
                "/api/control/rollback/apply",
                body=json.dumps(
                    {"target_checkpoint": "cp-1", "preview_token": token}
                ).encode("utf-8"),
            )
            assert st == 200
            _assert_security_headers(hdrs)
            applied = json.loads(body)
            assert applied["mutated"] is True
            assert applied["status"] == "rolled_back"
            assert target_a.read_text(encoding="utf-8") == "alpha-v1\n"
            assert target_b.read_text(encoding="utf-8") == "beta-v1\n"
            assert (tmp_path / "controls" / "rollbacks.jsonl").exists()

            # GET/POST /api/graph/impact
            st, hdrs, body = await _http_request(port, "GET", "/api/graph/impact?root=mod_a")
            assert st == 200
            _assert_security_headers(hdrs)
            assert json.loads(body)["ephemeral"] is True

            st, hdrs, body = await _http_request(
                port,
                "POST",
                "/api/graph/impact",
                body=json.dumps(
                    {"edges": {"mod_a": ["mod_b"], "mod_b": ["mod_c", "mod_a"]}, "root": "mod_a"}
                ).encode("utf-8"),
            )
            assert st == 200
            _assert_security_headers(hdrs)
            graph = json.loads(body)
            assert graph["ephemeral"] is True
            assert graph["impacted"] == ["mod_a", "mod_b", "mod_c"]
            assert graph["depth_map"] == {"mod_a": 0, "mod_b": 1, "mod_c": 2}
        finally:
            await server.stop()
            await bus.stop()
            index.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. Adaptive warm-up, per-event cooldown independence, and proposal safety
# ---------------------------------------------------------------------------


def test_warmup_and_proposal_safety(tmp_path: Path) -> None:
    now = [1000.0]
    clock = lambda: now[0]

    # Single error in 60s must NOT alert (min_count_floor=3)
    det = AdaptiveAnomalyDetector(
        warmup_min_samples=100,
        warmup_min_seconds=86400.0,
        min_count_floor=3,
        fallback_rate_threshold=5,
        clock=clock,
    )
    assert det.mode() == "fallback"
    assert det.observe("event_a", timestamp=now[0]) is None

    # Independent per-event cooldowns/windows: event_a storm does NOT suppress event_b
    alerts_a = [det.observe("event_a", timestamp=now[0] + i) for i in range(6)]
    assert any(a is not None and a.baseline_mode == "fallback" for a in alerts_a)
    alerts_b = [det.observe("event_b", timestamp=now[0] + i) for i in range(6)]
    assert any(a is not None and a.event_type == "event_b" for a in alerts_b)

    # Dual-criteria warm-up (1): sample count >= 100 transitions fallback -> adaptive
    det_samples = AdaptiveAnomalyDetector(
        warmup_min_samples=100,
        warmup_min_seconds=86400.0,
        min_count_floor=3,
        fallback_rate_threshold=5,
        clock=clock,
    )
    assert det_samples.mode() == "fallback"
    for i in range(99):
        det_samples.record_baseline_sample("event_x", 1.0)
    assert det_samples.mode() == "fallback"
    det_samples.record_baseline_sample("event_x", 1.0)
    assert det_samples.mode() == "adaptive"

    # Dual-criteria warm-up (2): elapsed time >= 86400s (24h) transitions fallback -> adaptive
    t_clock = [5000.0]
    det_time = AdaptiveAnomalyDetector(
        warmup_min_samples=100,
        warmup_min_seconds=86400.0,
        min_count_floor=3,
        fallback_rate_threshold=5,
        clock=lambda: t_clock[0],
    )
    assert det_time.mode() == "fallback"
    t_clock[0] += 86399.0
    assert det_time.mode() == "fallback"
    t_clock[0] += 1.0
    assert det_time.mode() == "adaptive"

    # Path-traversal and invalid identifiers rejected everywhere
    synth = ProposalSynthesizer(tmp_path)
    sample_anomaly = {
        "event_type": "event_a",
        "count": 5,
        "window_s": 60.0,
        "baseline_mode": "fallback",
        "score": 5.0,
        "threshold": 5.0,
        "timestamp": now[0],
        "message": "spike",
    }
    for bad in ("../escape", "a/b", "UPPER", "ab", ""):
        with pytest.raises(ValueError):
            validate_identifier(bad)
        with pytest.raises(ValueError):
            synth.synthesize(bad, sample_anomaly)

    # Valid proposal writes strictly inside <tmp_path>/.ops/rsi_proposals/
    out_path = synth.synthesize("valid_symbol_01", sample_anomaly, recommendation="inspect")
    expected_dir = (tmp_path / ".ops" / "rsi_proposals").resolve()
    assert out_path.resolve().parent == expected_dir
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["advisory_only"] is True
    assert data["auto_commit"] is False
    assert data["symbol"] == "valid_symbol_01"


# ---------------------------------------------------------------------------
# 6. Zero-sprawl gate and 100k-event vitals latency
# ---------------------------------------------------------------------------


def test_zero_sprawl_gate_and_100k_vitals_latency(tmp_path: Path) -> None:
    # Bundle size <= 150 KB gzipped
    gz_bundle = get_cockpit_bundle_gzip()
    assert len(gz_bundle) <= 150 * 1024, f"Gzipped bundle too large: {len(gz_bundle)} bytes"

    # Zero external CDN http:// or https:// links in HTML
    html = render_cockpit_html()
    ext_urls = re.findall(r"https?://[^\s\"'<>]+", html, flags=re.IGNORECASE)
    assert ext_urls == [], f"Found unexpected external URLs in cockpit HTML: {ext_urls}"

    # Zero generated graph blobs tracked in git
    tracked = subprocess.run(
        ["git", "ls-files"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    bad_blobs = [
        line
        for line in tracked.stdout.splitlines()
        if line.endswith(".graph.json") or "impact_graph" in Path(line).name
    ]
    assert bad_blobs == [], f"Found tracked graph blobs in git: {bad_blobs}"

    async def run() -> None:
        ctrl_dir = tmp_path / "ctrl_zero_sprawl"
        bus = EventBus(tmp_path / "perf.jsonl", rotate_gzip=False)
        index = StateIndex(tmp_path / "perf.db")
        controls = ControlPlane(ctrl_dir, event_bus=bus, state_index=index)
        server = CockpitServer(bus, index, controls, host="127.0.0.1", port=0)

        # Verify compute_impact_graph and POST /api/graph/impact write zero files
        before = _snapshot_tree(tmp_path)
        g = controls.compute_impact_graph(edges={"a": ["b"], "b": ["c"]}, root="a")
        assert g["ephemeral"] is True
        st, _, _ = await server.handle_raw_request(
            "POST",
            "/api/graph/impact",
            headers={"Host": "127.0.0.1:8080"},
            body=json.dumps({"edges": {"x": ["y"]}, "root": "x"}).encode("utf-8"),
            peer_ip="127.0.0.1",
        )
        assert st == 200
        after = _snapshot_tree(tmp_path)
        assert before == after, f"Impact graph wrote unexpected files: {after - before}"

        # Ingest 100,000 events into StateIndex in chunks
        total = 100_000
        chunk_size = 5_000
        base_ts = time.time()
        for start in range(1, total + 1, chunk_size):
            batch = [
                {
                    "event_id": eid,
                    "timestamp": base_ts + (eid * 0.001),
                    "event_type": "perf.tick",
                    "actor_id": f"worker-{eid % 16}",
                    "level": f"L{eid % 4}",
                    "role": "worker",
                    "lane_id": f"lane-{eid % 16}",
                    "task_id": f"task-{eid % 32}",
                    "correlation_id": f"corr-{eid % 32}",
                    "correlation_kind": "direct" if eid % 2 == 0 else "inferred",
                    "cost_usd": None if eid % 3 == 0 else (0.0 if eid % 3 == 1 else 0.001),
                    "status": "error" if eid % 100 == 0 else "ok",
                }
                for eid in range(start, min(start + chunk_size, total + 1))
            ]
            index.ingest_batch(batch)

        # Measure 50 direct calls to StateIndex.get_vitals()
        direct_ms: list[float] = []
        for _ in range(50):
            t0 = time.perf_counter()
            v = index.get_vitals()
            direct_ms.append((time.perf_counter() - t0) * 1000.0)
            assert v["total_events"] == total

        direct_p95 = _percentile(direct_ms, 95.0)
        assert direct_p95 < 25.0, f"StateIndex.get_vitals() p95 too high: {direct_p95:.3f} ms"

        # Measure 20 live HTTP GET /api/vitals calls on 127.0.0.1
        _, port = await server.start()
        try:
            http_ms: list[float] = []
            for _ in range(20):
                t0 = time.perf_counter()
                st, _, body = await _http_request(port, "GET", "/api/vitals")
                http_ms.append((time.perf_counter() - t0) * 1000.0)
                assert st == 200
                assert json.loads(body)["total_events"] == total

            http_p95 = _percentile(http_ms, 95.0)
            assert http_p95 < 25.0, f"Live GET /api/vitals p95 too high: {http_p95:.3f} ms"
        finally:
            await server.stop()
            index.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 7. CockpitAnomalyMonitor + auto_synthesize=True unit check
# ---------------------------------------------------------------------------


def test_cockpit_anomaly_monitor_auto_synthesize(tmp_path: Path) -> None:
    now = 2000.0
    det = AdaptiveAnomalyDetector(
        warmup_min_samples=100,
        warmup_min_seconds=86400.0,
        min_count_floor=3,
        fallback_rate_threshold=4,
        clock=lambda: now,
    )
    synth = ProposalSynthesizer(tmp_path)
    monitor = CockpitAnomalyMonitor(detector=det, synthesizer=synth, auto_synthesize=True)

    alerts = [
        monitor.record_event({"event_type": "tool.timeout", "timestamp": now + i})
        for i in range(4)
    ]
    assert any(a is not None for a in alerts)

    status = monitor.get_status()
    assert status["alert_count"] == 1
    assert len(monitor.list_alerts(limit=10)) == 1

    proposals = monitor.list_proposals()
    assert len(proposals) == 1
    assert proposals[0]["advisory_only"] is True
    assert proposals[0]["auto_commit"] is False
    assert proposals[0]["symbol"] == "tool_timeout"


# ---------------------------------------------------------------------------
# 8. Pass-1 Astra P1 regression tests (Epic #418)
# ---------------------------------------------------------------------------


def test_p1_rollback_restores_snapshot_and_removes_new_files(tmp_path: Path) -> None:
    controls = ControlPlane(tmp_path / "controls")
    existing = tmp_path / "existing.txt"
    created_later = tmp_path / "created_later.txt"
    existing.write_bytes(b"original-bytes\n")

    controls.register_checkpoint("cp-real", [str(existing), str(created_later)])
    existing.write_bytes(b"mutated-bytes\n")
    created_later.write_bytes(b"should-be-removed\n")

    preview = controls.rollback_preview("cp-real")
    assert preview["can_apply"] is True
    status, payload = controls.rollback_apply("cp-real", preview["preview_token"])
    assert status == 200
    assert payload["status"] == "rolled_back"
    assert payload["mutated"] is True
    assert existing.read_bytes() == b"original-bytes\n"
    assert not created_later.exists()
    assert str(existing.resolve()) in payload["restored_files"]
    assert str(created_later.resolve()) in payload["removed_files"]

    # Missing snapshot blob must fail with 500 and NOT consume preview token.
    cp_records = json.loads((tmp_path / "controls" / "checkpoints.json").read_text("utf-8"))
    blob_rel = cp_records["cp-real"]["snapshots"][0]["snapshot_file"]
    (tmp_path / "controls" / blob_rel).unlink()
    preview2 = controls.rollback_preview("cp-real")
    tok2 = preview2["preview_token"]
    status2, payload2 = controls.rollback_apply("cp-real", tok2)
    assert status2 == 500
    assert payload2["error"] == "checkpoint_snapshot_missing"
    assert payload2["mutated"] is False

    # Legacy checkpoint without snapshots must fail with 409.
    cp_records["cp-legacy"] = {"checkpoint_id": "cp-legacy", "files": ["x.py"]}
    (tmp_path / "controls" / "checkpoints.json").write_text(
        json.dumps(cp_records), encoding="utf-8"
    )
    status3, payload3 = controls.rollback_apply("cp-legacy")
    assert status3 == 409
    assert payload3["error"] == "checkpoint_has_no_snapshots"
    assert payload3["mutated"] is False

    # Checkpoint with only non-existent files reports noop/mutated=False honestly.
    never_existed = tmp_path / "never_existed.txt"
    controls.register_checkpoint("cp-noop", [str(never_existed)])
    status4, payload4 = controls.rollback_apply("cp-noop")
    assert status4 == 200
    assert payload4["status"] == "noop"
    assert payload4["mutated"] is False


def test_p1_lease_fail_closed_and_cross_instance_lock(tmp_path: Path) -> None:
    import threading
    from fractalpus.cockpit.controls import LeaseStateError

    state_dir = tmp_path / "controls"
    cp_a = ControlPlane(state_dir)
    cp_b = ControlPlane(state_dir)
    tracked = tmp_path / "tracked.txt"
    tracked.write_text("v1\n", encoding="utf-8")
    cp_a.register_checkpoint("cp-lock", [str(tracked)])
    tracked.write_text("v2\n", encoding="utf-8")

    # Malformed / corrupt / wrong-type leases.json must fail closed everywhere.
    leases_path = state_dir / "leases.json"
    for bad_content in (
        "{not-json",
        "[]",
        json.dumps({"w1": {"expires_at": True}}),
        json.dumps({"w1": "not-a-dict"}),
    ):
        leases_path.write_text(bad_content, encoding="utf-8")
        with pytest.raises(LeaseStateError):
            cp_a.active_leases()
        with pytest.raises(LeaseStateError):
            cp_a.acquire_lease("w2", "lane-1", ttl_s=60.0)
        with pytest.raises(LeaseStateError):
            cp_a.release_lease("w1")
        preview = cp_a.rollback_preview("cp-lock")
        assert preview["can_apply"] is False
        assert preview["conflict_reason"] == "lease_state_corrupt"
        status, payload = cp_a.rollback_apply("cp-lock")
        assert status == 409
        assert payload["error"] == "lease_state_corrupt"
        assert payload["mutated"] is False
        assert tracked.read_text(encoding="utf-8") == "v2\n"

    # Cross-instance lock: while cp_a holds the lock, cp_b.acquire_lease blocks until release.
    leases_path.unlink()
    acquired_order: list[str] = []
    b_started = threading.Event()
    b_done = threading.Event()

    def hold_a() -> None:
        with cp_a._lock:
            acquired_order.append("a_entered")
            b_started.wait(timeout=2.0)
            time.sleep(0.15)
            acquired_order.append("a_leaving")

    def run_b() -> None:
        b_started.set()
        cp_b.acquire_lease("worker-b", "lane-b", ttl_s=60.0)
        acquired_order.append("b_acquired")
        b_done.set()

    t_a = threading.Thread(target=hold_a)
    t_b = threading.Thread(target=run_b)
    t_a.start()
    t_b.start()
    t_a.join(timeout=5.0)
    t_b.join(timeout=5.0)
    assert b_done.is_set()
    assert acquired_order == ["a_entered", "a_leaving", "b_acquired"]

    # Rollback on cp_a sees cp_b's lease and returns 409.
    status, payload = cp_a.rollback_apply("cp-lock")
    assert status == 409
    assert payload["error"] == "active_worker_conflict"
    assert payload["mutated"] is False


def test_p1_tail_ledger_no_silent_skip_during_replay_suspension(tmp_path: Path) -> None:
    async def run() -> None:
        ledger = tmp_path / "tail_replay.jsonl"
        bus = EventBus(ledger, fsync_every_lines=1, fsync_interval_s=0.05, rotate_gzip=False)
        await bus.start()
        try:
            await bus.emit("ev.1", {"n": 1})
            await bus.emit("ev.2", {"n": 2})
            await asyncio.sleep(0.1)

            # Initial catch-up: suspend consumer after ev.1, append ev.3 BEFORE resuming.
            ait = bus.tail_ledger(last_event_id=0, poll_interval_s=0.01)
            first = await asyncio.wait_for(ait.__anext__(), timeout=2.0)
            assert first.event_id == 1

            ev3 = await bus.emit("ev.3", {"n": 3})
            await asyncio.sleep(0.1)

            second = await asyncio.wait_for(ait.__anext__(), timeout=2.0)
            third = await asyncio.wait_for(ait.__anext__(), timeout=2.0)
            assert [first.event_id, second.event_id, third.event_id] == [1, 2, ev3.event_id]

            # Rotation re-sync: rotate, emit ev.4 and ev.5, suspend after ev.4, emit ev.6.
            await bus.rotate_ledger()
            ev4 = await bus.emit("ev.4", {"n": 4})
            ev5 = await bus.emit("ev.5", {"n": 5})
            await asyncio.sleep(0.1)

            fourth = await asyncio.wait_for(ait.__anext__(), timeout=2.0)
            assert fourth.event_id == ev4.event_id

            ev6 = await bus.emit("ev.6", {"n": 6})
            await asyncio.sleep(0.1)

            fifth = await asyncio.wait_for(ait.__anext__(), timeout=2.0)
            sixth = await asyncio.wait_for(ait.__anext__(), timeout=2.0)
            assert [fourth.event_id, fifth.event_id, sixth.event_id] == [
                ev4.event_id,
                ev5.event_id,
                ev6.event_id,
            ]
            await ait.aclose()
        finally:
            await bus.stop()

    asyncio.run(run())


def test_p1_rotation_failure_surfaces_error_and_preserves_writer_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os as _os

    async def run() -> None:
        ledger = tmp_path / "rot_fail.jsonl"
        bus = EventBus(ledger, fsync_every_lines=1, fsync_interval_s=0.05, rotate_gzip=False)
        await bus.start()
        try:
            await bus.emit("before.fail", {"ok": True})
            await asyncio.sleep(0.1)

            real_replace = _os.replace

            def fail_replace(src: Any, dst: Any) -> None:
                raise OSError("simulated rename failure")

            monkeypatch.setattr(_os, "replace", fail_replace)
            with pytest.raises(OSError, match="simulated rename failure"):
                await bus.rotate_ledger()
            monkeypatch.setattr(_os, "replace", real_replace)

            # Writer must either be recovered and durably persist, or raise explicitly.
            assert bus._writer_task is not None and not bus._writer_task.done()
            ev_after = await bus.emit("after.fail", {"recovered": True})
            await bus.stop()
            persisted_ids = [ev.event_id for ev in bus.read_events_since(0)]
            assert ev_after.event_id in persisted_ids
        finally:
            await bus.stop()

    asyncio.run(run())


def test_p1_proposal_dir_symlink_or_junction_escape_rejected(tmp_path: Path) -> None:
    import os as _os

    repo_root = tmp_path / "repo"
    outside_dir = tmp_path / "outside"
    repo_root.mkdir()
    outside_dir.mkdir()
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir()
    proposals_link = ops_dir / "rsi_proposals"

    created_link = False
    if _os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(proposals_link), str(outside_dir)],
            capture_output=True,
            text=True,
        )
        created_link = proc.returncode == 0
    if not created_link:
        try:
            _os.symlink(outside_dir, proposals_link, target_is_directory=True)
            created_link = True
        except OSError:
            pytest.skip("Unable to create symlink or junction in this environment")

    synth = ProposalSynthesizer(repo_root)
    sample_anomaly = {
        "event_type": "err",
        "count": 5,
        "window_s": 60.0,
        "baseline_mode": "fallback",
        "score": 5.0,
        "threshold": 5.0,
        "timestamp": 1000.0,
        "message": "spike",
    }
    with pytest.raises(ValueError):
        synth.synthesize("valid_sym", sample_anomaly)
    with pytest.raises(ValueError):
        synth.list_proposals()
    assert list(outside_dir.iterdir()) == []


def test_p1_on_event_nonblocking_and_error_visibility(tmp_path: Path) -> None:
    import threading

    release = threading.Event()
    seen: list[int] = []

    def flaky_slow_cb(ev: SwarmEvent) -> None:
        if ev.event_id == 1:
            release.wait(timeout=2.0)
            raise RuntimeError("sqlite busy boom")
        seen.append(ev.event_id)

    async def run() -> None:
        bus = EventBus(
            tmp_path / "cb.jsonl",
            fsync_every_lines=10,
            rotate_gzip=False,
            on_event=flaky_slow_cb,
        )
        await bus.start()
        try:
            t0 = time.perf_counter()
            await bus.emit("cb.one", {"n": 1})
            await bus.emit("cb.two", {"n": 2})
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            # Event loop must NOT block on flaky_slow_cb waiting on release!
            assert elapsed_ms < 250.0, f"emit() stalled event loop for {elapsed_ms:.1f} ms"
            release.set()
        finally:
            await bus.stop()

    asyncio.run(run())
    # We need to inspect callback_errors via returning or closing over bus:
    # Run a second quick check capturing bus reference cleanly.
    bus_ref: list[EventBus] = []

    async def run_check() -> None:
        b = EventBus(
            tmp_path / "cb2.jsonl",
            fsync_every_lines=10,
            rotate_gzip=False,
            on_event=flaky_slow_cb,
        )
        bus_ref.append(b)
        release.set()
        await b.start()
        try:
            await b.emit("cb.one", {"n": 1})
            await b.emit("cb.two", {"n": 2})
        finally:
            await b.stop()

    seen.clear()
    asyncio.run(run_check())
    assert bus_ref[0].callback_errors == 1
    assert isinstance(bus_ref[0].last_callback_error, RuntimeError)
    assert seen == [2]


def test_p1_concurrent_lane_accounting_no_lost_delta(tmp_path: Path) -> None:
    import threading

    db_path = tmp_path / "concurrent_lanes.db"
    init_idx = StateIndex(db_path)
    init_idx.close()

    num_threads = 6
    events_per_thread = 50
    barrier = threading.Barrier(num_threads)
    errors: list[BaseException] = []

    def writer(tid: int) -> None:
        idx = StateIndex(db_path, timeout=10.0)
        try:
            barrier.wait(timeout=5.0)
            for i in range(events_per_thread):
                eid = tid * 1000 + i + 1
                idx.ingest_event(
                    {
                        "event_id": eid,
                        "timestamp": 1000.0 + eid,
                        "event_type": "work.step",
                        "actor_id": f"actor-{tid}",
                        "level": "L3",
                        "role": "worker",
                        "lane_id": "shared-lane",
                        "task_id": f"task-{eid}",
                        "correlation_id": f"corr-{eid}",
                        "correlation_kind": "direct",
                        "cost_usd": 0.5 if i % 3 == 0 else (0.0 if i % 3 == 1 else None),
                        "status": "error" if i % 5 == 0 else "ok",
                    }
                )
        except BaseException as exc:
            errors.append(exc)
        finally:
            idx.close()

    threads = [threading.Thread(target=writer, args=(t,)) for t in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)

    assert errors == [], f"Unexpected concurrent write errors: {errors}"

    verify = StateIndex(db_path)
    try:
        lanes = verify.get_lanes()
        assert len(lanes) == 1
        lane = lanes[0]
        total_expected = num_threads * events_per_thread
        expected_errors = num_threads * sum(1 for i in range(events_per_thread) if i % 5 == 0)
        expected_measured = num_threads * sum(0.5 for i in range(events_per_thread) if i % 3 == 0)
        expected_zero = num_threads * sum(1 for i in range(events_per_thread) if i % 3 == 1)
        expected_unmeasured = num_threads * sum(1 for i in range(events_per_thread) if i % 3 == 2)

        assert lane["total_events"] == total_expected
        assert lane["error_count"] == expected_errors
        assert lane["measured_cost_usd"] == pytest.approx(expected_measured)
        assert lane["zero_cost_events"] == expected_zero
        assert lane["unmeasured_cost_events"] == expected_unmeasured

        vitals = verify.get_vitals()
        assert vitals["total_events"] == total_expected
        assert vitals["total_errors"] == expected_errors
    finally:
        verify.close()
