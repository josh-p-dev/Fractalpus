"""Regression tests for Wave 18-J Epic B-4 (#495): CUL compounding visual QA engine.

Covers:
1. CLI subcommands via scripts.fractalpus_cli.main (visual-qa, index, pool, dogfood run).
2. VisualQaEngine direct inspection of real repo HTML/SVG fixtures and ephemeral loopback server.
3. Fail-closed origin pinning (BlockedOriginError on non-loopback remote origins).
4. Fail-closed kill-switch enforcement (KillSwitchError / TerminalUIError with 0 retries).
5. ElementStore BM25F indexing & latency receipts.
6. PoolScheduler tier isolation (zero SQLITE_BUSY, no Tier-3 head-of-line blocking).
7. Causal NDJSON trace compatibility with `fractalpus cul replay`.
"""

from __future__ import annotations

import functools
import http.server
import json
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.cul.modality_router import TerminalUIError
from fractalpus.cul.native_bridge import BlockedOriginError
from fractalpus.cul.pool_scheduler import KillSwitchError
from fractalpus.cul.visual_qa_engine import (
    VisualQaEngine,
    run_cul_pool_batch,
    run_element_index,
    run_visual_qa,
    verify_kill_switch_fail_closed,
)
from scripts import fractalpus_cli
CUL_LAB_HTML = REPO_ROOT / "docs" / "cul" / "Fractalpus-CUL-Lab.html"
TOPOLOGY_SVG = REPO_ROOT / "assets" / "fractal-topology-animated.svg"
CUL_ANIMATED_SVG = REPO_ROOT / "assets" / "fractalpus-cul-animated.svg"

REQUIRED_RECEIPT_KEYS = {
    "ok",
    "command",
    "target",
    "target_kind",
    "elements_indexed",
    "element_store_p99_ms",
    "assertions",
    "anomalies",
    "tier_breakdown",
    "zero_dollar_local_resolution_rate",
    "estimated_vision_tokens_saved",
    "pool_scheduler_sqlite_busy_count",
    "kill_switch_fail_closed_verified",
    "rust_cul_status",
    "tile_verification",
    "trace_path",
    "trace_records_written",
}


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def _start_loopback_server(directory: Path) -> tuple[http.server.ThreadingHTTPServer, str]:
    handler = functools.partial(_QuietHandler, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/"


def _parse_json_stdout(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    captured = capsys.readouterr()
    assert captured.out.strip(), f"Expected JSON stdout, got empty output (stderr={captured.err!r})"
    return json.loads(captured.out)


# ---------------------------------------------------------------------------
# 1. CLI tests via scripts.fractalpus_cli.main
# ---------------------------------------------------------------------------


def test_cli_cul_visual_qa_html(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_path = tmp_path / "elements.db"
    trace_path = tmp_path / "outcomes.jsonl"
    rc = fractalpus_cli.main(
        [
            "cul",
            "visual-qa",
            "--target",
            str(CUL_LAB_HTML),
            "--db",
            str(db_path),
            "--trace-out",
            str(trace_path),
            "--json",
        ]
    )
    assert rc == 0
    payload = _parse_json_stdout(capsys)
    assert payload["ok"] is True
    assert payload["target_kind"] == "html"
    assert payload["elements_indexed"] > 0
    assert payload["trace_records_written"] > 0
    assert trace_path.exists()


def test_cli_cul_index(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_path = tmp_path / "elements.db"
    rc = fractalpus_cli.main(
        [
            "cul",
            "index",
            "--source",
            str(CUL_LAB_HTML),
            "--query",
            "CUL",
            "--db",
            str(db_path),
            "--limit",
            "5",
            "--json",
        ]
    )
    assert rc == 0
    payload = _parse_json_stdout(capsys)
    assert payload["ok"] is True
    assert payload["elements_indexed"] > 0
    assert isinstance(payload["hits"], list)


def test_cli_cul_pool_inline_and_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    tasks = [
        {"id": "t0-a", "tier": 0, "kind": "dom_check"},
        {"id": "t1-a", "tier": 1, "kind": "contrast_check"},
        {"id": "t3-a", "tier": 3, "kind": "vision_fallback"},
    ]
    db_inline = tmp_path / "pool_inline.db"
    rc_inline = fractalpus_cli.main(
        [
            "cul",
            "pool",
            "--workers",
            "4",
            "--tasks",
            json.dumps(tasks),
            "--db",
            str(db_inline),
            "--json",
        ]
    )
    assert rc_inline == 0
    payload_inline = _parse_json_stdout(capsys)
    assert payload_inline["ok"] is True
    assert payload_inline["sqlite_busy_count"] == 0

    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(json.dumps(tasks), encoding="utf-8")
    db_file = tmp_path / "pool_file.db"
    rc_file = fractalpus_cli.main(
        [
            "cul",
            "pool",
            "--workers",
            "4",
            "--tasks",
            str(tasks_file),
            "--db",
            str(db_file),
            "--json",
        ]
    )
    assert rc_file == 0
    payload_file = _parse_json_stdout(capsys)
    assert payload_file["ok"] is True
    assert payload_file["sqlite_busy_count"] == 0


@pytest.mark.parametrize("bad_tasks", ["not-valid-json", "{}", "[1, 2]"])
def test_cli_cul_pool_invalid_tasks_exits_one(
    bad_tasks: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "pool_bad.db"
    rc = fractalpus_cli.main(
        [
            "cul",
            "pool",
            "--workers",
            "2",
            "--tasks",
            bad_tasks,
            "--db",
            str(db_path),
            "--json",
        ]
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert (captured.out + captured.err).strip()


def test_cli_cul_visual_qa_blocks_remote_origin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "blocked.db"
    rc = fractalpus_cli.main(
        [
            "cul",
            "visual-qa",
            "--target",
            "https://example.com/",
            "--db",
            str(db_path),
            "--json",
        ]
    )
    assert rc == 1
    payload = _parse_json_stdout(capsys)
    assert payload.get("ok") is False


def test_cli_dogfood_run_unit_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ops_dir = tmp_path / "ops"
    json_out = tmp_path / "dogfood_receipt.json"
    rc = fractalpus_cli.main(
        [
            "dogfood",
            "run",
            "--repo-root",
            str(REPO_ROOT),
            "--ops-dir",
            str(ops_dir),
            "--unit-only",
            "--json",
            "--json-out",
            str(json_out),
        ]
    )
    assert rc == 0
    payload = _parse_json_stdout(capsys)
    assert payload.get("overall_status") != "error"
    assert json_out.exists()
    assert json.loads(json_out.read_text(encoding="utf-8")) == payload


# ---------------------------------------------------------------------------
# 2. VisualQaEngine direct tests on real repo fixtures & loopback server
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fixture_path", "expected_kind"),
    [
        (CUL_LAB_HTML, "html"),
        (TOPOLOGY_SVG, "svg"),
        (CUL_ANIMATED_SVG, "svg"),
    ],
)
def test_visual_qa_engine_real_fixtures(
    fixture_path: Path, expected_kind: str, tmp_path: Path
) -> None:
    assert fixture_path.exists(), f"Missing fixture: {fixture_path}"
    db_path = tmp_path / f"{fixture_path.stem}.db"
    trace_path = tmp_path / f"{fixture_path.stem}.jsonl"
    with VisualQaEngine(db_path=db_path, trace_path=trace_path) as engine:
        receipt = engine.inspect_target(fixture_path)

    assert REQUIRED_RECEIPT_KEYS.issubset(receipt.keys())
    assert receipt["ok"] is True
    assert receipt["command"] == "visual-qa"
    assert receipt["target_kind"] == expected_kind
    assert receipt["elements_indexed"] > 0
    assert isinstance(receipt["element_store_p99_ms"], (int, float))
    assert receipt["element_store_p99_ms"] >= 0.0
    assert receipt["pool_scheduler_sqlite_busy_count"] == 0
    assert receipt["kill_switch_fail_closed_verified"] is True
    assert receipt["trace_records_written"] > 0


def test_visual_qa_engine_loopback_http_server(tmp_path: Path) -> None:
    server, base_url = _start_loopback_server(CUL_LAB_HTML.parent)
    try:
        url = f"{base_url}{CUL_LAB_HTML.name}"
        receipt = run_visual_qa(
            url,
            db_path=tmp_path / "loopback.db",
            trace_path=tmp_path / "loopback.jsonl",
        )
    finally:
        server.shutdown()
        server.server_close()

    assert REQUIRED_RECEIPT_KEYS.issubset(receipt.keys())
    assert receipt["ok"] is True
    assert receipt["target_kind"] == "localhost_url"
    assert receipt["elements_indexed"] > 0
    assert receipt["trace_records_written"] > 0


# ---------------------------------------------------------------------------
# 3. Fail-closed origin pinning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("remote_url", ["https://example.com/", "http://1.2.3.4:80/"])
def test_origin_pinning_rejects_non_loopback(remote_url: str, tmp_path: Path) -> None:
    with VisualQaEngine(db_path=tmp_path / "origin.db") as engine:
        with pytest.raises(BlockedOriginError):
            engine.inspect_target(remote_url)

    with pytest.raises(BlockedOriginError):
        run_visual_qa(remote_url, db_path=tmp_path / "origin2.db")


# ---------------------------------------------------------------------------
# 4. Fail-closed kill-switch enforcement
# ---------------------------------------------------------------------------


def test_verify_kill_switch_fail_closed_helper() -> None:
    result = verify_kill_switch_fail_closed()
    assert isinstance(result, dict)
    if "retries" in result:
        assert result["retries"] == 0
    if "attempts" in result:
        assert result["attempts"] <= 1


def test_engaged_kill_switch_sentinel_raises(tmp_path: Path) -> None:
    sentinel = tmp_path / "KILL_SWITCH"
    sentinel.write_text("engaged", encoding="utf-8")
    assert issubclass(KillSwitchError, TerminalUIError)

    with VisualQaEngine(db_path=tmp_path / "ks.db", kill_switch_path=sentinel) as engine:
        with pytest.raises(KillSwitchError):
            engine.inspect_target(CUL_LAB_HTML)

    with pytest.raises(KillSwitchError):
        run_visual_qa(
            CUL_LAB_HTML,
            db_path=tmp_path / "ks2.db",
            kill_switch_path=sentinel,
        )


# ---------------------------------------------------------------------------
# 5. ElementStore BM25F indexing & concurrent lookup
# ---------------------------------------------------------------------------


def test_run_element_index_bm25f(tmp_path: Path) -> None:
    result = run_element_index(
        CUL_LAB_HTML,
        "CUL",
        db_path=tmp_path / "index.db",
        limit=10,
    )
    assert result["ok"] is True
    assert result["elements_indexed"] > 0
    assert isinstance(result["hits"], list)
    assert len(result["hits"]) > 0
    assert result["query_latency_ms"] >= 0.0
    assert result["p99_latency_ms"] >= 0.0


# ---------------------------------------------------------------------------
# 6. PoolScheduler tier isolation
# ---------------------------------------------------------------------------


def test_pool_scheduler_tier_isolation(tmp_path: Path) -> None:
    tasks = [
        {"id": f"tier0-{i}", "tier": 0, "kind": "dom_check"} for i in range(4)
    ] + [
        {"id": f"tier1-{i}", "tier": 1, "kind": "contrast_check"} for i in range(3)
    ] + [
        {"id": f"tier2-{i}", "tier": 2, "kind": "tile_diff"} for i in range(2)
    ] + [
        {"id": f"tier3-{i}", "tier": 3, "kind": "vision_fallback"} for i in range(3)
    ]
    result = run_cul_pool_batch(
        4,
        tasks,
        db_path=tmp_path / "pool_iso.db",
        tier3_vision_slots=2,
    )
    assert result["ok"] is True
    assert result["sqlite_busy_count"] == 0
    assert result["head_of_line_blocked"] is False
    assert result["tasks_total"] == len(tasks)


# ---------------------------------------------------------------------------
# 7. Causal NDJSON trace compatibility with `fractalpus cul replay`
# ---------------------------------------------------------------------------


def test_causal_trace_replay_compatibility(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "replay.db"
    trace_path = tmp_path / "replay_outcomes.jsonl"

    rc_qa = fractalpus_cli.main(
        [
            "cul",
            "visual-qa",
            "--target",
            str(CUL_LAB_HTML),
            "--db",
            str(db_path),
            "--trace-out",
            str(trace_path),
            "--json",
        ]
    )
    assert rc_qa == 0
    _ = capsys.readouterr()

    lines = [ln for ln in trace_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) > 0
    expected_fields = {
        "task_success",
        "dirty_rect_hit",
        "preempted",
        "abstained",
        "action_latency_ms",
        "tier",
        "target",
        "zero_dollar_local",
    }
    first_record = json.loads(lines[0])
    assert expected_fields.issubset(first_record.keys())

    rc_replay = fractalpus_cli.main(
        [
            "cul",
            "replay",
            "--outcomes-log",
            str(trace_path),
            "--json",
        ]
    )
    assert rc_replay == 0
    replay_payload = _parse_json_stdout(capsys)
    assert replay_payload["summary"]["count"] > 0


# ---------------------------------------------------------------------------
# 8. Astra Pass-1 regression tests + tile hash verification
# ---------------------------------------------------------------------------


def test_kill_switch_env_var_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FRACTALPUS_CUL_KILL_SWITCH", "1")
    db_path = tmp_path / "ks_env.db"
    tasks_json = json.dumps([{"id": "t0", "tier": 0, "kind": "dom_check"}])

    with pytest.raises(KillSwitchError):
        run_visual_qa(CUL_LAB_HTML, db_path=db_path)

    with pytest.raises(KillSwitchError):
        run_element_index(CUL_LAB_HTML, "CUL", db_path=db_path)

    with pytest.raises(KillSwitchError):
        run_cul_pool_batch(2, [{"id": "t0", "tier": 0}], db_path=db_path)

    for argv in (
        ["cul", "visual-qa", "--target", str(CUL_LAB_HTML), "--db", str(db_path), "--json"],
        ["cul", "index", "--source", str(CUL_LAB_HTML), "--query", "CUL", "--db", str(db_path), "--json"],
        ["cul", "pool", "--workers", "2", "--tasks", tasks_json, "--db", str(db_path), "--json"],
    ):
        rc = fractalpus_cli.main(argv)
        assert rc == 1
        payload = _parse_json_stdout(capsys)
        assert payload["ok"] is False
        assert payload["error_type"] == "KillSwitchError"


def test_kill_switch_sentinel_explicit_and_default_path_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "ks_sentinel.db"
    explicit_sentinel = tmp_path / "custom_kill_switch"
    explicit_sentinel.write_text("engaged\n", encoding="utf-8")
    tasks_json = json.dumps([{"id": "t0", "tier": 0, "kind": "dom_check"}])

    # Explicit kill_switch_path / --kill-switch-path
    with pytest.raises(KillSwitchError):
        run_visual_qa(CUL_LAB_HTML, db_path=db_path, kill_switch_path=explicit_sentinel)
    with pytest.raises(KillSwitchError):
        run_element_index(CUL_LAB_HTML, "CUL", db_path=db_path, kill_switch_path=explicit_sentinel)
    with pytest.raises(KillSwitchError):
        run_cul_pool_batch(2, [{"id": "t0", "tier": 0}], db_path=db_path, kill_switch_path=explicit_sentinel)

    for argv in (
        [
            "cul",
            "visual-qa",
            "--target",
            str(CUL_LAB_HTML),
            "--db",
            str(db_path),
            "--kill-switch-path",
            str(explicit_sentinel),
            "--json",
        ],
        [
            "cul",
            "index",
            "--source",
            str(CUL_LAB_HTML),
            "--query",
            "CUL",
            "--db",
            str(db_path),
            "--kill-switch-path",
            str(explicit_sentinel),
            "--json",
        ],
        [
            "cul",
            "pool",
            "--workers",
            "2",
            "--tasks",
            tasks_json,
            "--db",
            str(db_path),
            "--kill-switch-path",
            str(explicit_sentinel),
            "--json",
        ],
    ):
        rc = fractalpus_cli.main(argv)
        assert rc == 1
        payload = _parse_json_stdout(capsys)
        assert payload["ok"] is False
        assert payload["error_type"] == "KillSwitchError"

    # Default .ops/cul_kill_switch when cwd is tmp_path
    default_sentinel = tmp_path / ".ops" / "cul_kill_switch"
    default_sentinel.parent.mkdir(parents=True, exist_ok=True)
    default_sentinel.write_text("engaged\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(KillSwitchError):
        run_visual_qa(CUL_LAB_HTML, db_path=db_path)
    with pytest.raises(KillSwitchError):
        run_element_index(CUL_LAB_HTML, "CUL", db_path=db_path)
    with pytest.raises(KillSwitchError):
        run_cul_pool_batch(2, [{"id": "t0", "tier": 0}], db_path=db_path)

    for argv in (
        ["cul", "visual-qa", "--target", str(CUL_LAB_HTML), "--db", str(db_path), "--json"],
        ["cul", "index", "--source", str(CUL_LAB_HTML), "--query", "CUL", "--db", str(db_path), "--json"],
        ["cul", "pool", "--workers", "2", "--tasks", tasks_json, "--db", str(db_path), "--json"],
    ):
        rc = fractalpus_cli.main(argv)
        assert rc == 1
        payload = _parse_json_stdout(capsys)
        assert payload["ok"] is False
        assert payload["error_type"] == "KillSwitchError"


def test_loopback_redirect_to_remote_origin_blocked(tmp_path: Path) -> None:
    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", "https://example.com")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{port}/redirect"
        with pytest.raises(BlockedOriginError):
            run_visual_qa(url, db_path=tmp_path / "redir_qa.db")
        with pytest.raises(BlockedOriginError):
            run_element_index(url, "CUL", db_path=tmp_path / "redir_idx.db")
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "unc_path",
    [
        r"\\server\share\file.html",
        "//server/share/file.html",
        r"\\?\UNC\server\share\file.html",
        r"\\.\pipe\test",
    ],
)
def test_unc_and_device_paths_blocked_before_fs_calls(
    unc_path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbid_fs(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(f"Filesystem call occurred for UNC/device path: {unc_path!r}")

    monkeypatch.setattr(Path, "is_file", _forbid_fs)
    monkeypatch.setattr(Path, "read_text", _forbid_fs)
    monkeypatch.setattr(Path, "resolve", _forbid_fs)

    with pytest.raises(BlockedOriginError):
        run_visual_qa(unc_path, db_path=tmp_path / "unc_qa.db")

    with pytest.raises(BlockedOriginError):
        run_element_index(unc_path, "CUL", db_path=tmp_path / "unc_idx.db")


def test_honest_tier3_escalation_and_budget_exhaustion(tmp_path: Path) -> None:
    anomaly_html = tmp_path / "anomaly.html"
    anomaly_html.write_text(
        """<!doctype html>
<html>
  <head>
    <title>Anomaly Fixture</title>
    <style>
      :root { --fg: #111111; --bg: #ffffff; }
    </style>
  </head>
  <body>
    <img src="broken.png">
    <button id="go">Go</button>
  </body>
</html>
""",
        encoding="utf-8",
    )

    # With sufficient paid budget: genuinely escalates unresolved anomalies to Tier 3.
    res_budgeted = run_visual_qa(
        anomaly_html,
        db_path=tmp_path / "tier3_ok.db",
        trace_path=tmp_path / "tier3_ok.jsonl",
        paid_budget_usd=1.0,
    )
    assert len(res_budgeted["anomalies"]) == 1
    assert res_budgeted["anomalies"][0]["id"] == "html_img_alt"
    assert res_budgeted["tier_breakdown"]["tier3"] >= 1
    assert res_budgeted["zero_dollar_local_resolution_rate"] < 1.0
    assert res_budgeted["budget_exhausted"] is False

    # With zero budget: honestly records budget_exhausted & abstained, never claims 100% local.
    res_zero = run_visual_qa(
        anomaly_html,
        db_path=tmp_path / "tier3_zero.db",
        trace_path=tmp_path / "tier3_zero.jsonl",
        paid_budget_usd=0.0,
    )
    assert len(res_zero["anomalies"]) == 1
    assert res_zero["tier_breakdown"]["tier3"] == 0
    assert res_zero["zero_dollar_local_resolution_rate"] < 1.0
    assert res_zero["budget_exhausted"] is True
    assert res_zero["budget_exhausted_count"] >= 1
    assert res_zero["abstained_count"] >= 1


def test_pool_scheduler_tier_isolated_executors_no_hol_blocking() -> None:
    tasks = [
        {"id": f"t3-slow-{i}", "tier": 3, "kind": "vision_fallback", "duration_ms": 250}
        for i in range(4)
    ] + [
        {"id": f"t0-fast-{i}", "tier": 0, "kind": "dom_check", "duration_ms": 0}
        for i in range(4)
    ]
    result = run_cul_pool_batch(
        4,
        tasks,
        db_path=":memory:",
        tier3_vision_slots=4,
    )
    assert result["ok"] is True
    assert result["sqlite_busy_count"] == 0
    assert result["head_of_line_blocked"] is False
    t0_results = [r for r in result["results"] if r["tier"] == 0]
    assert len(t0_results) == 4
    assert all(r["ok"] is True and r["latency_ms"] < 100.0 for r in t0_results)


def test_visual_qa_engine_sqlite_connections_bounded(tmp_path: Path) -> None:
    db_path = tmp_path / "bounded.db"
    trace_path = tmp_path / "bounded.jsonl"
    conn_counts: list[int] = []
    with VisualQaEngine(db_path=db_path, trace_path=trace_path) as engine:
        for _ in range(5):
            receipt = engine.inspect_target(CUL_LAB_HTML)
            assert receipt["ok"] is True
            conn_counts.append(len(engine.element_store._connections))

    assert len(conn_counts) == 5
    # Initial warmed steady-state count is 1 main thread + up to 4 query workers (5 max).
    assert conn_counts[0] <= 5
    assert conn_counts[-1] == conn_counts[0]


def test_cli_cul_visual_qa_default_outcomes_log_and_replay(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "default_trace.db"
    outcomes_log = tmp_path / "outcomes.jsonl"

    rc_qa = fractalpus_cli.main(
        [
            "cul",
            "visual-qa",
            "--target",
            str(CUL_LAB_HTML),
            "--db",
            str(db_path),
            "--outcomes-log",
            str(outcomes_log),
            "--json",
        ]
    )
    assert rc_qa == 0
    qa_payload = _parse_json_stdout(capsys)
    assert qa_payload["ok"] is True
    assert qa_payload["trace_records_written"] > 0
    assert outcomes_log.exists()
    assert Path(qa_payload["trace_path"]).resolve() == outcomes_log.resolve()

    rc_replay = fractalpus_cli.main(
        [
            "cul",
            "replay",
            "--outcomes-log",
            str(outcomes_log),
            "--json",
        ]
    )
    assert rc_replay == 0
    replay_payload = _parse_json_stdout(capsys)
    assert replay_payload["summary"]["count"] > 0


def test_cli_human_summaries_no_question_marks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "human.db"
    trace_path = tmp_path / "human.jsonl"

    # 1. cul visual-qa
    rc_qa = fractalpus_cli.main(
        [
            "cul",
            "visual-qa",
            "--target",
            str(CUL_LAB_HTML),
            "--db",
            str(db_path),
            "--trace-out",
            str(trace_path),
        ]
    )
    assert rc_qa == 0
    out_qa = capsys.readouterr().out.strip()
    assert out_qa and "?" not in out_qa
    assert "assertions=" in out_qa
    assert "element_store_p99_ms=" in out_qa
    assert "zero_dollar_local_resolution_rate=" in out_qa

    # 2. cul index
    rc_idx = fractalpus_cli.main(
        [
            "cul",
            "index",
            "--source",
            str(CUL_LAB_HTML),
            "--query",
            "CUL",
            "--db",
            str(db_path),
            "--limit",
            "5",
        ]
    )
    assert rc_idx == 0
    out_idx = capsys.readouterr().out.strip()
    assert out_idx and "?" not in out_idx
    assert "hits=" in out_idx
    assert "p99_ms=" in out_idx

    # 3. cul pool
    tasks_json = json.dumps([{"id": "t0", "tier": 0, "kind": "dom_check"}])
    rc_pool = fractalpus_cli.main(
        [
            "cul",
            "pool",
            "--workers",
            "2",
            "--tasks",
            tasks_json,
            "--db",
            str(tmp_path / "human_pool.db"),
        ]
    )
    assert rc_pool == 0
    out_pool = capsys.readouterr().out.strip()
    assert out_pool and "?" not in out_pool
    assert "completed=" in out_pool
    assert "failed=" in out_pool

    # 4. dogfood run
    rc_dog = fractalpus_cli.main(
        [
            "dogfood",
            "run",
            "--repo-root",
            str(REPO_ROOT),
            "--ops-dir",
            str(tmp_path / "human_dogfood_ops"),
            "--unit-only",
        ]
    )
    assert rc_dog == 0
    out_dog = capsys.readouterr().out.strip()
    assert out_dog and "?" not in out_dog
    assert "stages=" in out_dog
    assert "unit_verified=" in out_dog
    assert "live_verified=" in out_dog


def test_tile_hash_comparison_unchanged_then_dirty(tmp_path: Path) -> None:
    html_file = tmp_path / "tile_target.html"
    tile_cache_dir = tmp_path / "tiles"
    db_path = tmp_path / "tile.db"

    html_file.write_text(
        "<!doctype html><html><head><title>Tile Test</title></head><body><h1>Alpha</h1></body></html>\n",
        encoding="utf-8",
    )

    first = run_visual_qa(html_file, db_path=db_path, tile_cache_dir=tile_cache_dir)
    tv1 = first["tile_verification"]
    assert tv1["baseline_found"] is False
    assert tv1["dirty_tiles"] == tv1["tile_count"]
    assert tv1["unchanged_tiles"] == 0
    assert tv1["cache_hit"] is False

    second = run_visual_qa(html_file, db_path=db_path, tile_cache_dir=tile_cache_dir)
    tv2 = second["tile_verification"]
    assert tv2["baseline_found"] is True
    assert tv2["unchanged_tiles"] > 0
    assert tv2["dirty_tiles"] == 0
    assert tv2["dirty_rect_hit"] is True
    assert tv2["cache_hit"] is True

    html_file.write_text(
        "<!doctype html><html><head><title>Tile Test Modified</title></head><body><h1>Beta Changed</h1></body></html>\n",
        encoding="utf-8",
    )

    third = run_visual_qa(html_file, db_path=db_path, tile_cache_dir=tile_cache_dir)
    tv3 = third["tile_verification"]
    assert tv3["baseline_found"] is True
    assert tv3["dirty_tiles"] > 0
    assert tv3["cache_hit"] is False
