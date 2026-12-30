"""End-to-end tests for the Ghost Hands / CUL Benchmark Crucible."""

from __future__ import annotations

import getpass
import json
import socket
from pathlib import Path

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.ghost_hands.benchmark_crucible.runner import (
    PrivacyRailError,
    resolve_repo_root,
    run_benchmark,
    validate_captures_dir,
)
from fractalpus.ghost_hands.benchmark_crucible.scenarios import (
    MultiAppFixtureServer,
    list_scenarios,
)
from fractalpus.ghost_hands.benchmark_crucible.scorecard import (
    SCHEMA_VERSION,
    anonymize_payload,
    anonymize_text,
    build_scorecard,
    load_scorecard,
    render_markdown_scorecard,
    write_scorecards,
)


def _assert_latency_percentiles(block: dict[str, object]) -> None:
    assert block["samples"] > 0
    assert block["min_ms"] > 0
    assert block["p50_ms"] > 0
    assert block["p95_ms"] >= block["p50_ms"]
    assert block["max_ms"] >= block["p95_ms"]
    assert block["mean_ms"] > 0


def test_benchmark_crucible_python_api_e2e(tmp_path: Path) -> None:
    scenario_ids = {spec.scenario_id for spec in list_scenarios()}
    assert len(scenario_ids) >= 3
    assert {
        "web-workspace-crud",
        "multi-app-sync",
        "os-subprocess-and-focus-probe",
    }.issubset(scenario_ids)

    captures_dir = tmp_path / "captures"
    result = run_benchmark(captures_dir=captures_dir)

    summary = result["summary"]
    assert summary["task_success_rate"] == 1.0
    assert summary["status"] == "pass"
    assert summary["tasks_passed"] == summary["tasks_total"]
    assert summary["tasks_total"] >= 3

    latency = result["latency"]
    _assert_latency_percentiles(latency["grounding_latency_ms"])
    _assert_latency_percentiles(latency["action_latency_ms"])
    _assert_latency_percentiles(latency["step_latency_ms"])

    isolation = result["isolation"]
    assert isolation["focus_stolen"] == 0
    assert isolation["leaked_processes"] == 0

    cost = result["cost_accounting"]
    assert cost["s0_deterministic_steps"] > 0
    assert cost["s0_tokens"] == 0
    assert cost["s0_cost_usd"] == 0.0
    assert cost["s1_hosted_jev_calls"] == 0
    assert cost["s1_input_tokens"] == 0
    assert cost["s1_output_tokens"] == 0
    assert cost["s1_cost_usd"] == 0.0
    assert isinstance(cost["honesty_note"], str) and cost["honesty_note"].strip()

    scorecard = build_scorecard(result)
    out_dir = tmp_path / "out"
    paths = write_scorecards(scorecard, out_dir)
    assert paths["json"].exists()
    assert paths["markdown"].exists()

    reloaded = load_scorecard(paths["json"])
    assert reloaded["schema_version"] == SCHEMA_VERSION
    assert reloaded["summary"]["status"] == "pass"

    md = render_markdown_scorecard(reloaded)
    assert "## Summary" in md or "Summary" in md
    assert "Latency" in md
    assert "Isolation" in md
    assert "Cost" in md
    assert paths["markdown"].read_text(encoding="utf-8") == md


def test_anonymization_strips_user_home_and_host() -> None:
    user = getpass.getuser()
    home = str(Path.home())
    home_posix = home.replace("\\", "/")
    host = socket.gethostname()

    raw_text = f"home={home} posix={home_posix} user={user} host={host}"
    clean_text = anonymize_text(raw_text)
    assert "<HOME>" in clean_text
    assert home not in clean_text
    assert home_posix not in clean_text
    if len(user) >= 2:
        assert user not in clean_text
        assert "<USER>" in clean_text
    if len(host) >= 2:
        assert host not in clean_text
        assert "<HOST>" in clean_text

    payload = {
        "paths": [home, home_posix],
        "meta": {"user": user, "host": host, "count": 3, "ok": True, "empty": None},
    }
    clean_payload = anonymize_payload(payload)
    assert clean_payload["paths"] == ["<HOME>", "<HOME>"]
    if len(user) >= 2:
        assert clean_payload["meta"]["user"] == "<USER>"
    if len(host) >= 2:
        assert clean_payload["meta"]["host"] == "<HOST>"
    assert clean_payload["meta"]["count"] == 3
    assert clean_payload["meta"]["ok"] is True
    assert clean_payload["meta"]["empty"] is None


def test_privacy_rail_default_and_rejection(tmp_path: Path) -> None:
    default_dir = validate_captures_dir(None, repo_root=tmp_path, run_id="r1")
    expected = (tmp_path / ".ops" / "captures" / "benchmark_crucible" / "r1").resolve()
    assert default_dir == expected

    assert issubclass(PrivacyRailError, ValueError)
    with pytest.raises(PrivacyRailError):
        validate_captures_dir(tmp_path / "fractalpus" / "bad_captures", repo_root=tmp_path)

    with pytest.raises(PrivacyRailError):
        validate_captures_dir(tmp_path, repo_root=tmp_path)

    real_repo_root = resolve_repo_root()
    bad_cli_dir = real_repo_root / "fractalpus" / "bad_captures_4490"
    assert not bad_cli_dir.exists()
    rc = cli_main(
        [
            "gh-benchmark",
            "run",
            "--output-dir",
            str(tmp_path / "cli_out"),
            "--captures-dir",
            str(bad_cli_dir),
            "--json",
        ]
    )
    assert rc != 0
    assert not bad_cli_dir.exists()


def test_cli_auto_discovery_and_e2e_run_and_scorecard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir = tmp_path / "out"
    cap_dir = tmp_path / "captures"

    rc = cli_main(
        [
            "gh-benchmark",
            "run",
            "--output-dir",
            str(out_dir),
            "--captures-dir",
            str(cap_dir),
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    sc = payload["scorecard"]
    assert sc["summary"]["task_success_rate"] == 1.0
    assert sc["isolation"]["focus_stolen"] == 0
    assert sc["isolation"]["leaked_processes"] == 0
    json_path = Path(payload["artifacts"]["json"])
    md_path = Path(payload["artifacts"]["markdown"])
    assert json_path.exists()
    assert md_path.exists()

    rc_md = cli_main(
        ["gh-benchmark", "scorecard", "--input", str(json_path), "--format", "markdown"]
    )
    md_out = capsys.readouterr().out
    assert rc_md == 0
    assert "Summary" in md_out
    assert "Latency" in md_out
    assert "Isolation" in md_out

    rc_json = cli_main(
        ["gh-benchmark", "scorecard", "--input", str(json_path), "--format", "json"]
    )
    json_out = json.loads(capsys.readouterr().out)
    assert rc_json == 0
    loaded_sc = json_out.get("scorecard", json_out)
    assert loaded_sc["schema_version"] == "1.0"

    single_out = tmp_path / "single_out"
    single_cap = tmp_path / "single_cap"
    rc_single = cli_main(
        [
            "gh-benchmark",
            "run",
            "--scenario",
            "web-workspace-crud",
            "--output-dir",
            str(single_out),
            "--captures-dir",
            str(single_cap),
            "--json",
        ]
    )
    single_payload = json.loads(capsys.readouterr().out)
    assert rc_single == 0
    assert single_payload["scorecard"]["summary"]["tasks_total"] == 1

    os_out = tmp_path / "os_out"
    os_cap = tmp_path / "os_cap"
    rc_os = cli_main(
        [
            "gh-benchmark",
            "run",
            "--scenario",
            "os-subprocess-and-focus-probe",
            "--output-dir",
            str(os_out),
            "--captures-dir",
            str(os_cap),
            "--json",
        ]
    )
    os_payload = json.loads(capsys.readouterr().out)
    assert rc_os == 0
    assert os_payload["scorecard"]["summary"]["tasks_total"] == 1
    assert os_payload["scorecard"]["isolation"]["leaked_processes"] == 0


def test_fixture_server_port_closed_after_teardown() -> None:
    with MultiAppFixtureServer() as srv:
        port = srv.port
        with socket.create_connection(("127.0.0.1", port), timeout=2.0):
            pass

    with pytest.raises(OSError), socket.create_connection(("127.0.0.1", port), timeout=1.0):
        pass


def test_jev_usage_cost_accounting_separation(tmp_path: Path) -> None:
    result = run_benchmark(
        scenario_ids=["web-workspace-crud"],
        captures_dir=tmp_path / "cap",
        jev_usage={
            "calls": 2,
            "input_tokens": 120,
            "output_tokens": 30,
            "cost_usd": 0.004,
            "provider": "hosted_jev_api",
        },
    )
    cost = result["cost_accounting"]
    assert cost["s0_tokens"] == 0
    assert cost["s0_cost_usd"] == 0.0
    assert cost["s1_hosted_jev_calls"] == 2
    assert cost["s1_input_tokens"] == 120
    assert cost["s1_output_tokens"] == 30
    assert cost["s1_cost_usd"] == 0.004
    assert cost["s1_provider"] == "hosted_jev_api"
    assert cost["total_cost_usd"] == 0.004
