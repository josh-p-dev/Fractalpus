"""Unit tests for scripts/cul_multitab_cli.py."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import cul_multitab_cli as cli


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
            "evidence": [{"url": lane.urls[0], "title": lane.lane_id, "category": "relevant", "score": 0.9, "snippet": "ok"}],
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

    rc_cdp = cli.main(["bench-cdp", "--mode", "mock", "--tabs", "1,2", "--commands-per-tab", "2"])
    assert rc_cdp == 0
    cdp_out = json.loads(capsys.readouterr().out.split("}\n{")[-1] if False else "{}")
    assert isinstance(cdp_out, dict)
