"""P46-4 (#5286): Real-Time Zero-Jargon Multi-Agent Mission Control Live Stream tests."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from fractalpus.mission_control.data import (
    LIVE_FEED_SCHEMA_VERSION,
    LiveMissionFeed,
    collect_live_feed_delta,
    format_plain_english_event,
    scrub_live_feed_payload,
    scrub_live_feed_text,
)
from fractalpus.mission_control.server import create_cockpit_server

UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


def _build_sensitive_samples() -> dict[str, str]:
    """Build synthetic sensitive paths and tokens dynamically without literals."""
    win_home = "C:" + "\\" + "Us" + "ers" + "\\" + "alice" + "\\" + "repo" + "\\" + "secret.txt"
    posix_home = "/" + "ho" + "me" + "/" + "bob" + "/workspace/private.env"
    mac_home = "/" + "Us" + "ers" + "/" + "carol" + "/Documents/keys.txt"
    api_tok = "s" + "k" + "-" + "proj" + "9876543210abcdef9876543210"
    gh_tok = "gh" + "p" + "_" + "1234567890abcdefghijklmnopqrstuvwxyz"
    return {
        "win_home": win_home,
        "posix_home": posix_home,
        "mac_home": mac_home,
        "api_tok": api_tok,
        "gh_tok": gh_tok,
    }


def _seed_mission_ops_repo(
    root: Path,
    *,
    agent_count: int = 260,
    extra_agent_note: str = "Working on mission control telemetry",
) -> None:
    """Populate a synthetic .ops directory with agents, epics, S0 receipts, and Ghost Hands leases."""
    lanes_dir = root / ".ops" / "lanes"
    lanes_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(agent_count):
        lane_payload = {
            "lane_id": f"lane-{idx:03d}",
            "agent": f"worker-{idx:03d}",
            "status": "running" if idx % 3 != 0 else "completed",
            "task": f"Process shard {idx} ({extra_agent_note})",
            "updated_utc": "2026-12-30T20:00:00Z",
        }
        (lanes_dir / f"lane_{idx:03d}.json").write_text(
            json.dumps(lane_payload),
            encoding="utf-8",
        )

    epics_payload = {
        "updated_utc": "2026-12-30T20:00:00Z",
        "epics": [
            {
                "id": "P46-4",
                "title": "Real-Time Mission Control Live Feed",
                "status": "in_progress",
                "progress_pct": 75,
            },
            {
                "id": "P46-5",
                "title": "Zero-Jargon Operator Summaries",
                "status": "active",
                "progress_pct": 40,
            },
        ],
    }
    (root / ".ops" / "mega_epics_cache.json").write_text(
        json.dumps(epics_payload),
        encoding="utf-8",
    )

    smartscripts_dir = root / ".ops" / "smartscripts"
    smartscripts_dir.mkdir(parents=True, exist_ok=True)
    receipts = [
        {
            "script": "fast_lint_check",
            "tier": "S0",
            "speedup_x": 14.2,
            "elapsed_ms": 18.5,
            "status": "ok",
            "timestamp_utc": "2026-12-30T20:01:00Z",
        },
        {
            "script": "delta_index_scan",
            "tier": "S0",
            "speedup_x": 9.5,
            "elapsed_ms": 11.0,
            "status": "ok",
            "timestamp_utc": "2026-12-30T20:01:05Z",
        },
    ]
    (smartscripts_dir / "exec_receipts.jsonl").write_text(
        "\n".join(json.dumps(item) for item in receipts) + "\n",
        encoding="utf-8",
    )

    ghost_leases_dir = root / ".ops" / "ghost_hands" / "leases"
    ghost_leases_dir.mkdir(parents=True, exist_ok=True)
    for seat_idx in range(3):
        lease_payload = {
            "seat_id": f"ghost-seat-{seat_idx}",
            "holder": f"browser-agent-{seat_idx}",
            "status": "active",
            "surface": "isolated-browser",
            "updated_utc": "2026-12-30T20:01:10Z",
        }
        (ghost_leases_dir / f"seat_{seat_idx}.json").write_text(
            json.dumps(lease_payload),
            encoding="utf-8",
        )


def _http_request(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return (
                int(resp.status),
                {k.lower(): v for k, v in resp.headers.items()},
                resp.read(),
            )
    except urllib.error.HTTPError as exc:
        return (
            int(exc.code),
            {k.lower(): v for k, v in exc.headers.items()},
            exc.read(),
        )


def _parse_sse_frames(raw_text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw_text.replace("\r\n", "\n").split("\n\n"):
        lines = [line for line in block.split("\n") if line.strip() and not line.startswith(":")]
        if not lines:
            continue
        frame: dict[str, Any] = {}
        data_lines: list[str] = []
        for line in lines:
            if line.startswith("id:"):
                frame["id"] = line[3:].strip()
            elif line.startswith("event:"):
                frame["event"] = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            frame["data_raw"] = "\n".join(data_lines)
            frame["data"] = json.loads(frame["data_raw"])
        frames.append(frame)
    return frames


def test_scale_latency_and_zero_invented_caps(tmp_path: Path) -> None:
    """260+ agents poll without caps and incremental 2-file deltas complete in <50ms."""
    _seed_mission_ops_repo(tmp_path, agent_count=260)

    feed = LiveMissionFeed(tmp_path)
    initial = feed.poll_delta(since_seq=0)

    assert initial["schema_version"] == LIVE_FEED_SCHEMA_VERSION
    assert initial["counts"]["agents"] >= 260
    assert initial["counts"]["epics"] >= 2
    assert initial["counts"]["s0_speedups"] >= 2
    assert initial["counts"]["ghost_hands_seats"] >= 3
    assert initial["events"], "Initial poll should emit live feed events"

    seqs = [int(ev["seq"]) for ev in initial["events"]]
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)
    assert seqs[0] >= 1

    latest_seq = int(initial["latest_seq"])
    assert latest_seq == feed.latest_seq
    assert latest_seq >= seqs[-1]

    # Modify exactly 2 agent files with new content and bumped mtime to guarantee change detection.
    lanes_dir = tmp_path / ".ops" / "lanes"
    for idx in (5, 255):
        target = lanes_dir / f"lane_{idx:03d}.json"
        updated_payload = {
            "lane_id": f"lane-{idx:03d}",
            "agent": f"worker-{idx:03d}",
            "status": "completed",
            "task": f"Finished shard {idx} cleanly after incremental update",
            "updated_utc": "2026-12-30T20:05:00Z",
        }
        target.write_text(json.dumps(updated_payload), encoding="utf-8")
        stat = target.stat()
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    t0 = time.perf_counter()
    delta = feed.poll_delta(since_seq=latest_seq)
    wall_elapsed_s = time.perf_counter() - t0

    assert delta["elapsed_ms"] < 50.0
    assert wall_elapsed_s < 0.05
    assert delta["since_seq"] == latest_seq
    assert delta["counts"]["agents"] >= 260
    assert delta["events"], "Modified agent files must emit incremental delta events"
    assert len(delta["events"]) < 260
    for ev in delta["events"]:
        assert int(ev["seq"]) > latest_seq

    # Also exercise collect_live_feed_delta helper with existing feed instance.
    empty_delta = collect_live_feed_delta(tmp_path, since_seq=delta["latest_seq"], feed=feed)
    assert empty_delta["events"] == []


def test_plain_english_zero_jargon_formatting() -> None:
    """All event categories format into plain English with raw UUIDs stripped."""
    sample_uuid = str(uuid.uuid4())
    samples = {
        "agent": {
            "agent": f"worker-{sample_uuid}",
            "status": "running",
            "task": f"Analyzing telemetry for {sample_uuid}",
        },
        "epic": {
            "id": f"epic-{sample_uuid}",
            "title": f"Mission Control Stream {sample_uuid}",
            "status": "in_progress",
            "progress_pct": 80,
        },
        "s0_speedup": {
            "script": f"fast_scan_{sample_uuid}",
            "speedup_x": 12.5,
            "elapsed_ms": 14.2,
            "status": "ok",
        },
        "ghost_hands": {
            "seat_id": f"seat-{sample_uuid}",
            "holder": f"browser-{sample_uuid}",
            "status": "active",
            "surface": "isolated-browser",
        },
        "summary": {
            "agents": 260,
            "epics": 2,
            "s0_speedups": 4,
            "ghost_hands_seats": 3,
            "note": f"Snapshot {sample_uuid}",
        },
    }

    for category, payload in samples.items():
        headline = format_plain_english_event(category, payload)
        assert isinstance(headline, str)
        assert len(headline.strip()) >= 8
        assert sample_uuid not in headline
        assert UUID_RE.search(headline) is None


def test_privacy_and_path_scrubbing_direct_and_in_feed(tmp_path: Path) -> None:
    """User-home paths and token-shaped strings are scrubbed in helpers and LiveMissionFeed."""
    sensitive = _build_sensitive_samples()
    raw_text = (
        f"Win={sensitive['win_home']} "
        f"Posix={sensitive['posix_home']} "
        f"Mac={sensitive['mac_home']} "
        f"Tok={sensitive['api_tok']} "
        f"Gh={sensitive['gh_tok']}"
    )

    scrubbed_text = scrub_live_feed_text(raw_text)
    assert "<local-path>" in scrubbed_text
    assert "<redacted-token>" in scrubbed_text
    for secret_val in sensitive.values():
        assert secret_val not in scrubbed_text

    nested_payload = {
        "path": sensitive["win_home"],
        "nested": [
            {"posix": sensitive["posix_home"], "count": 42, "ok": True},
            (sensitive["api_tok"], sensitive["gh_tok"]),
        ],
    }
    scrubbed_payload = scrub_live_feed_payload(nested_payload)
    serialized = json.dumps(scrubbed_payload)
    assert "<local-path>" in serialized
    assert "<redacted-token>" in serialized
    assert scrubbed_payload["nested"][0]["count"] == 42
    assert scrubbed_payload["nested"][0]["ok"] is True
    for secret_val in sensitive.values():
        assert secret_val not in serialized

    # Verify scrubbing through LiveMissionFeed.poll_delta()
    _seed_mission_ops_repo(
        tmp_path,
        agent_count=3,
        extra_agent_note=f"path={sensitive['win_home']} tok={sensitive['api_tok']}",
    )
    feed = LiveMissionFeed(tmp_path)
    delta = feed.poll_delta(since_seq=0)
    delta_json = json.dumps(delta)
    assert "<local-path>" in delta_json
    assert "<redacted-token>" in delta_json
    for secret_val in sensitive.values():
        assert secret_val not in delta_json


def test_live_loopback_http_and_sse_end_to_end(tmp_path: Path) -> None:
    """Live loopback HTTP /api/live-feed and SSE /api/stream enforce auth, deltas, and scrubbing."""
    sensitive = _build_sensitive_samples()
    _seed_mission_ops_repo(
        tmp_path,
        agent_count=5,
        extra_agent_note=f"checked {sensitive['posix_home']} with {sensitive['gh_tok']}",
    )

    server, _url, token = create_cockpit_server(
        tmp_path,
        host="127.0.0.1",
        port=0,
        include_prs=False,
    )
    host, port = server.server_address[0], server.server_address[1]
    base_url = f"http://{host}:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # 1. Unauthenticated requests must be rejected with 401.
        status_feed_unauth, _, _ = _http_request(f"{base_url}/api/live-feed")
        status_stream_unauth, _, _ = _http_request(f"{base_url}/api/stream?once=1")
        assert status_feed_unauth == 401
        assert status_stream_unauth == 401

        auth_headers = {"Authorization": f"Bearer {token}"}

        # 2. Authenticated GET /api/live-feed returns full initial feed, scrubbed.
        status_feed, headers_feed, body_feed = _http_request(
            f"{base_url}/api/live-feed",
            headers=auth_headers,
        )
        assert status_feed == 200
        assert "application/json" in headers_feed.get("content-type", "")
        feed_data = json.loads(body_feed.decode("utf-8"))
        assert feed_data["schema_version"] == LIVE_FEED_SCHEMA_VERSION
        assert "latest_seq" in feed_data
        assert "counts" in feed_data
        assert "events" in feed_data
        assert "summary" in feed_data
        assert feed_data["counts"]["agents"] >= 5
        assert len(feed_data["events"]) >= 5
        body_feed_text = body_feed.decode("utf-8")
        assert sensitive["posix_home"] not in body_feed_text
        assert sensitive["gh_tok"] not in body_feed_text

        # 3. Incremental GET /api/live-feed?since_seq=<latest_seq> returns empty events.
        latest_seq = int(feed_data["latest_seq"])
        status_inc, _, body_inc = _http_request(
            f"{base_url}/api/live-feed?since_seq={latest_seq}",
            headers=auth_headers,
        )
        assert status_inc == 200
        inc_data = json.loads(body_inc.decode("utf-8"))
        assert inc_data["events"] == []
        assert int(inc_data["since_seq"]) == latest_seq

        # 4. Authenticated GET /api/stream?once=1 returns valid text/event-stream SSE frames.
        status_sse, headers_sse, body_sse = _http_request(
            f"{base_url}/api/stream?once=1",
            headers=auth_headers,
        )
        assert status_sse == 200
        assert "text/event-stream" in headers_sse.get("content-type", "")
        sse_text = body_sse.decode("utf-8")
        assert sensitive["posix_home"] not in sse_text
        assert sensitive["gh_tok"] not in sse_text

        frames = _parse_sse_frames(sse_text)
        assert frames, "SSE /api/stream?once=1 must emit at least one frame"
        for frame in frames:
            assert "id" in frame and frame["id"] != ""
            assert "event" in frame and frame["event"] != ""
            assert "data" in frame and isinstance(frame["data"], dict)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)
