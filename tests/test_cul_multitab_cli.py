"""Unit tests for scripts/cul_multitab_cli.py."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import cul_multitab_cli as cli


def test_no_eager_benchmark_imports() -> None:
    assert not hasattr(cli, "_cdp_bench")
    assert not hasattr(cli, "_hwnd_bench")
    assert "_cul_bench_cul_cdp_multitab_bench" not in sys.modules
    assert "_cul_bench_cul_hwnd_scaling_bench" not in sys.modules


def test_load_benchmark_module_missing_raises_clear_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_BENCHMARKS_DIR", tmp_path)
    with pytest.raises(FileNotFoundError, match="not found"):
        cli._load_benchmark_module("cul_cdp_multitab_bench")


def test_parse_lane_spec_arg_formats() -> None:
    lane = cli.parse_lane_spec_arg("cdp concurrency|https://example.com/a,https://example.com/b", 0)
    assert lane.lane_id == "lane-1"
    assert lane.query == "cdp concurrency"
    assert lane.urls == ["https://example.com/a", "https://example.com/b"]

    named = cli.parse_lane_spec_arg("alpha::hwnd scaling|https://example.com/c", 1)
    assert named.lane_id == "alpha"
    assert named.query == "hwnd scaling"
    assert named.urls == ["https://example.com/c"]


@pytest.mark.parametrize("bad", ["no-pipe", "|https://example.com", "query|", "  |  "])
def test_parse_lane_spec_arg_invalid(bad: str) -> None:
    with pytest.raises(ValueError):
        cli.parse_lane_spec_arg(bad, 0)


def test_load_lanes_sources(tmp_path: Path) -> None:
    from_args = cli.load_lanes(lane_args=["q1|https://a.example", "id2::q2|https://b.example"])
    assert [l.lane_id for l in from_args] == ["lane-1", "id2"]

    list_file = tmp_path / "lanes_list.json"
    list_file.write_text(
        json.dumps([{"id": "f1", "query": "fq1", "urls": ["https://f1.example"]}]),
        encoding="utf-8",
    )
    from_list = cli.load_lanes(lanes_file=list_file)
    assert len(from_list) == 1
    assert from_list[0].lane_id == "f1"

    dict_file = tmp_path / "lanes_dict.json"
    dict_file.write_text(
        json.dumps({"lanes": [{"lane_id": "d1", "query": "dq1", "urls": ["https://d1.example"]}]}),
        encoding="utf-8",
    )
    from_dict = cli.load_lanes(lanes_file=dict_file)
    assert len(from_dict) == 1
    assert from_dict[0].lane_id == "d1"

    from_single = cli.load_lanes(query="single", urls=["https://s1.example", "https://s2.example"])
    assert len(from_single) == 1
    assert from_single[0].urls == ["https://s1.example", "https://s2.example"]

    with pytest.raises(ValueError):
        cli.load_lanes()


def test_load_digest_urls_formats(tmp_path: Path) -> None:
    txt_file = tmp_path / "urls.txt"
    txt_file.write_text("# comment\n\nhttps://a.example\nhttps://b.example\n", encoding="utf-8")
    assert cli.load_digest_urls(urls_file=txt_file) == ["https://a.example", "https://b.example"]

    json_list = tmp_path / "urls_list.json"
    json_list.write_text(json.dumps(["https://c.example", "https://d.example"]), encoding="utf-8")
    assert cli.load_digest_urls(urls_file=json_list) == ["https://c.example", "https://d.example"]

    json_obj = tmp_path / "urls_obj.json"
    json_obj.write_text(json.dumps({"urls": ["https://e.example"]}), encoding="utf-8")
    assert cli.load_digest_urls(urls_file=json_obj, urls=["https://f.example,https://g.example"]) == [
        "https://e.example",
        "https://f.example",
        "https://g.example",
    ]


def test_run_parallel_lanes_speedup_compression_and_focus() -> None:
    lanes = [
        cli.LaneSpec("l1", "q1", ["https://a.example"], scout_mode="live"),
        cli.LaneSpec("l2", "q2", ["https://b.example"], scout_mode="mock"),
        cli.LaneSpec("l3", "q3", ["https://c.example"], scout_mode="mock"),
    ]

    def runner(lane: cli.LaneSpec) -> dict:
        time.sleep(0.05)
        return {
            "scout_mode": lane.scout_mode,
            "jev_mode": "fallback",
            "honesty_label": "live_verified" if lane.scout_mode == "live" else "unit_verified",
            "raw_chars": 1000,
            "capsule_chars": 200,
            "reduction_pct": 80.0,
            "kept_count": 1,
            "total_capsules": 1,
            "evidence": [
                {
                    "url": lane.urls[0],
                    "title": lane.lane_id,
                    "category": "relevant",
                    "score": 0.9,
                    "snippet": "ok",
                }
            ],
        }

    res = cli.run_parallel_lanes(
        lanes,
        max_workers=3,
        measure_serial=True,
        lane_runner=runner,
        focus_probe=lambda: 12345,
    )
    assert res["lanes_total"] == 3
    assert res["lanes_succeeded"] == 3
    assert res["lanes_failed"] == 0
    assert res["focus_stolen"] == 0
    assert res["serial_mode"] == "measured"
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert res["parallel_elapsed_s"] < res["serial_elapsed_s"]
        assert res["wall_clock_speedup_x"] > 1.5
    assert res["raw_chars"] == 3000
    assert res["capsule_chars"] == 600
    assert res["chars_saved"] == 2400
    assert res["reduction_pct"] == 80.0
    assert res["estimated_tokens_saved"] == 600
    assert res["honesty_label"] == "live_verified"
    assert [l["lane_id"] for l in res["lanes"]] == ["l1", "l2", "l3"]


def test_run_parallel_lanes_focus_stolen_and_partial_failure() -> None:
    lanes = [
        cli.LaneSpec("slow", "q1", ["https://a.example"]),
        cli.LaneSpec("boom", "q2", ["https://b.example"]),
        cli.LaneSpec("fast", "q3", ["https://c.example"]),
    ]
    focus_seq = iter([100, 200])

    def runner(lane: cli.LaneSpec) -> dict:
        if lane.lane_id == "boom":
            raise RuntimeError("simulated tab error")
        if lane.lane_id == "slow":
            time.sleep(0.03)
        return {
            "scout_mode": "mock",
            "jev_mode": "fallback",
            "raw_chars": 100,
            "capsule_chars": 50,
            "reduction_pct": 50.0,
            "kept_count": 1,
            "total_capsules": 1,
            "evidence": [],
        }

    res = cli.run_parallel_lanes(
        lanes,
        max_workers=3,
        lane_runner=runner,
        focus_probe=lambda: next(focus_seq),
    )
    assert res["focus_stolen"] == 1
    assert res["lanes_succeeded"] == 2
    assert res["lanes_failed"] == 1
    assert res["honesty_label"] == "unit_verified"
    assert [l["lane_id"] for l in res["lanes"]] == ["slow", "boom", "fast"]
    assert res["lanes"][1]["ok"] is False
    assert "simulated tab error" in res["lanes"][1]["error"]


def test_run_parallel_lanes_timeout_does_not_hang() -> None:
    lanes = [
        cli.LaneSpec("fast", "q1", ["https://a.example"]),
        cli.LaneSpec("hang", "q2", ["https://b.example"]),
    ]

    def runner(lane: cli.LaneSpec) -> dict:
        if lane.lane_id == "hang":
            time.sleep(1.5)
        return {
            "scout_mode": "mock",
            "jev_mode": "fallback",
            "raw_chars": 120,
            "capsule_chars": 60,
            "reduction_pct": 50.0,
            "kept_count": 1,
            "total_capsules": 1,
            "evidence": [],
        }

    t0 = time.perf_counter()
    res = cli.run_parallel_lanes(
        lanes,
        max_workers=2,
        timeout_s=0.15,
        lane_runner=runner,
        focus_probe=lambda: 1,
    )
    elapsed = time.perf_counter() - t0
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed < 0.9
    assert res["lanes_succeeded"] == 1
    assert res["lanes_failed"] == 1
    by_id = {l["lane_id"]: l for l in res["lanes"]}
    assert by_id["fast"]["ok"] is True
    assert by_id["hang"]["ok"] is False
    assert "TimeoutError" in str(by_id["hang"]["error"])


def test_run_parallel_lanes_measure_serial_passes_no_cache() -> None:
    calls: list[tuple[str, bool]] = []
    lanes = [cli.LaneSpec("l1", "q1", ["https://a.example"])]

    def runner_with_no_cache(lane: cli.LaneSpec, *, no_cache: bool = False) -> dict:
        calls.append((lane.lane_id, no_cache))
        return {
            "scout_mode": "mock",
            "jev_mode": "fallback",
            "raw_chars": 50,
            "capsule_chars": 25,
            "reduction_pct": 50.0,
            "kept_count": 1,
            "total_capsules": 1,
            "evidence": [],
        }

    cli.run_parallel_lanes(
        lanes,
        max_workers=1,
        measure_serial=True,
        lane_runner=runner_with_no_cache,
        focus_probe=lambda: 1,
    )
    assert calls == [("l1", False), ("l1", True)]


def test_main_run_and_bench_cdp_mock(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_file = tmp_path / "run.json"
    rc = cli.main(
        [
            "run",
            "--lane",
            "a::concurrency|https://example.com/a",
            "--lane",
            "b::benchmark|https://example.com/b",
            "--scout-mode",
            "mock",
            "--json",
            "--out",
            str(out_file),
        ]
    )
    assert rc == 0
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["tool"] == "cul_multitab_cli"
    assert payload["lanes_total"] == 2
    assert payload["focus_stolen"] == 0
    capsys.readouterr()

    bench_path = cli._BENCHMARKS_DIR / "cul_cdp_multitab_bench.py"
    if not bench_path.is_file():
        pytest.skip("benchmarks/cul/cul_cdp_multitab_bench.py not yet present")

    rc_cdp = cli.main(["bench-cdp", "--mode", "mock", "--tabs", "1,2", "--commands-per-tab", "2"])
    assert rc_cdp == 0
    cdp_out = json.loads(capsys.readouterr().out)
    assert isinstance(cdp_out, dict)
    assert "results" in cdp_out or "mode" in cdp_out or "benchmark" in cdp_out or len(cdp_out) > 0


def test_main_r7_subcommands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    r7_path = REPO_ROOT / "scripts" / "cul_r7_reports.py"
    if not r7_path.is_file():
        pytest.skip("scripts/cul_r7_reports.py not yet present")

    ux_out = tmp_path / "ux.html"
    assert cli.main(
        [
            "review-ux",
            "--url",
            "https://example.com",
            "--desktop",
            "--mobile",
            "--brief",
            "Check layout",
            "--mode",
            "mock",
            "--format",
            "html",
            "--out",
            str(ux_out),
        ]
    ) == 0
    ux_html = ux_out.read_text(encoding="utf-8")
    assert "Summary" in ux_html
    assert "Sources" in ux_html

    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    (frames_dir / "frame_01.png").write_bytes(b"\x89PNG\r\n\x1a\nfakeframe")
    frames_out = tmp_path / "frames.md"
    assert cli.main(
        [
            "check-frames",
            "--dir",
            str(frames_dir),
            "--brief",
            "Inspect frame",
            "--mode",
            "mock",
            "--format",
            "markdown",
            "--out",
            str(frames_out),
        ]
    ) == 0
    assert "## Summary" in frames_out.read_text(encoding="utf-8")

    img_a = tmp_path / "a.png"
    img_b = tmp_path / "b.png"
    img_a.write_bytes(b"same-bytes")
    img_b.write_bytes(b"same-bytes")
    cmp_out = tmp_path / "compare.json"
    assert cli.main(
        [
            "compare",
            "--a",
            str(img_a),
            "--b",
            str(img_b),
            "--mode",
            "mock",
            "--format",
            "json",
            "--out",
            str(cmp_out),
        ]
    ) == 0
    cmp_payload = json.loads(cmp_out.read_text(encoding="utf-8"))
    assert cmp_payload["workflow"] == "compare"

    urls_file = tmp_path / "urls.txt"
    urls_file.write_text("# comment\nhttps://example.com/1\nhttps://example.com/2\n", encoding="utf-8")
    assert cli.main(
        [
            "digest",
            "--topic",
            "CUL v3 digest",
            "--urls-file",
            str(urls_file),
            "--max-tabs",
            "4",
            "--mode",
            "mock",
            "--format",
            "json",
        ]
    ) == 0
    digest_payload = json.loads(capsys.readouterr().out)
    assert digest_payload["workflow"] == "digest"


def test_main_run_ssrf_blocked_returns_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(
        [
            "run",
            "--query",
            "test",
            "--urls",
            "http://169.254.169.254/latest/meta-data/",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 2
    assert "BLOCKED_SSRF" in out


def test_main_run_ssrf_blocked_returns_exit_2_even_with_succeeding_lane(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fake_run_web_rag(query: str, **kwargs: object) -> dict:
        if query == "ok":
            return {
                "scout_mode": "mock",
                "jev_mode": "fallback",
                "raw_chars": 100,
                "capsule_chars": 50,
                "reduction_pct": 50.0,
                "kept_count": 1,
                "total_capsules": 1,
                "urls_requested": 1,
                "urls_succeeded": 1,
                "urls_failed": 0,
                "blocked_urls": [],
                "evidence": [],
            }
        return {
            "scout_mode": "mock",
            "jev_mode": "fallback",
            "raw_chars": 0,
            "capsule_chars": 0,
            "reduction_pct": 0.0,
            "kept_count": 0,
            "total_capsules": 0,
            "urls_requested": 1,
            "urls_succeeded": 0,
            "urls_failed": 1,
            "blocked_urls": [
                {
                    "url": "http://169.254.169.254/latest/meta-data/",
                    "reason": "BLOCKED_SSRF",
                    "detail": "blocked private IP",
                }
            ],
            "evidence": [],
        }

    monkeypatch.setattr(cli._web_rag, "run_web_rag", fake_run_web_rag)
    rc = cli.main(
        [
            "run",
            "--lane",
            "good::ok|https://example.com/ok",
            "--lane",
            "bad::ssrf|http://169.254.169.254/latest/meta-data/",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 2
    assert "## Blocked URLs" in out
    assert "BLOCKED_SSRF" in out


def test_main_run_all_blocked_robots_returns_exit_2(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fake_run_web_rag(query: str, **kwargs: object) -> dict:
        return {
            "scout_mode": "mock",
            "jev_mode": "fallback",
            "raw_chars": 0,
            "capsule_chars": 0,
            "reduction_pct": 0.0,
            "kept_count": 0,
            "total_capsules": 0,
            "urls_requested": 1,
            "urls_succeeded": 0,
            "urls_failed": 1,
            "blocked_urls": [
                {
                    "url": "https://example.com/disallowed",
                    "reason": "BLOCKED_ROBOTS",
                    "detail": "disallowed by robots.txt",
                }
            ],
            "evidence": [],
        }

    monkeypatch.setattr(cli._web_rag, "run_web_rag", fake_run_web_rag)
    rc = cli.main(
        [
            "run",
            "--query",
            "robots",
            "--urls",
            "https://example.com/disallowed",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 2
    assert "BLOCKED_ROBOTS" in out


def test_main_review_ux_ssrf_blocked_returns_exit_2(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeR7:
        @staticmethod
        def build_review_ux_report(url: str, **kwargs: object) -> dict:
            return {
                "workflow": "review-ux",
                "metadata": {"blocked_reason": "BLOCKED_SSRF", "url": url},
                "summary": "BLOCKED_SSRF",
            }

        @staticmethod
        def render_html_report(report: dict) -> str:
            return f"<html><body>{report['metadata']['blocked_reason']}</body></html>\n"

        @staticmethod
        def render_markdown_report(report: dict) -> str:
            return f"## Summary\n\n{report['metadata']['blocked_reason']}\n"

    monkeypatch.setattr(cli, "_load_r7_reports", lambda: FakeR7())
    rc = cli.main(
        [
            "review-ux",
            "--url",
            "http://169.254.169.254/latest/meta-data/",
            "--mode",
            "mock",
            "--format",
            "markdown",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 2
    assert "BLOCKED_SSRF" in out
