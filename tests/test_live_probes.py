"""Unit and hermeticity tests for fractalpus.live_probes."""
from __future__ import annotations

import json
from pathlib import Path
import sys

from fractalpus import live_probes

EXPECTED_PROBE_IDS: tuple[str, ...] = (
    "core.bus_contract",
    "core.bus_roundtrip",
    "core.config_loader",
    "core.capability_discovery",
    "jev.adapter_offline",
    "jev.gates_offline",
    "jev.tile_search",
    "memory.graveyard_recall",
    "memory.graveyard_graph",
    "memory.prior_art_consult",
    "ops.org_vitals",
    "ops.pcp_engine",
    "smartscript.pre_pr_verify",
    "hook.session_start",
    "hook.universal_safety",
    "hook.pcp_recovery",
    "hook.shift_staleness",
    "hook.topology_guard",
    "hook.post_tool_use",
    "hook.symbol_guard",
    "hook.dogfood_telemetry",
    "hook.wire_lexicon",
    "hook.spool_filter",
)

EXPECTED_HONESTY_LEVELS: tuple[str, ...] = (
    "UNAVAILABLE",
    "PRESENT_ONLY",
    "UNIT_VERIFIED",
    "LIVE_VERIFIED",
    "FAILED",
    "TIMED_OUT",
)


def _snapshot_dir(path: Path) -> dict[str, tuple[int, int]]:
    if not path.exists():
        return {}
    snap: dict[str, tuple[int, int]] = {}
    for p in sorted(path.rglob("*")):
        if p.is_file():
            st = p.stat()
            snap[str(p.relative_to(path))] = (st.st_size, st.st_mtime_ns)
    return snap


def test_probe_specs_ids_and_budget_sum() -> None:
    ids = tuple(spec.id for spec in live_probes.PROBE_SPECS)
    assert len(ids) == 23
    assert ids == EXPECTED_PROBE_IDS
    total_budget = sum(spec.budget_ms for spec in live_probes.PROBE_SPECS)
    assert total_budget == 1770
    assert total_budget < 2000


def test_honesty_levels_and_schema() -> None:
    assert live_probes.HONESTY_LEVELS == EXPECTED_HONESTY_LEVELS
    report = live_probes.run_live_probes(skip_live=True)
    assert set(report.keys()) == {
        "schema_version",
        "command",
        "include_network",
        "wall_ms",
        "budget_ms",
        "probes",
        "summary",
    }
    assert report["schema_version"] == "1.0"
    assert report["command"] == "fractalpus capabilities --verify-live"
    assert report["include_network"] is False
    assert report["budget_ms"] == 1950
    assert set(report["summary"].keys()) == set(EXPECTED_HONESTY_LEVELS)
    assert len(report["probes"]) == 23
    for row in report["probes"]:
        assert set(row.keys()) == {
            "id",
            "status",
            "duration_ms",
            "budget_ms",
            "failure_code",
            "remediation",
        }
        assert row["status"] in {"PRESENT_ONLY", "UNAVAILABLE"}


def test_scrubbed_env_strips_api_keys(tmp_path: Path, monkeypatch) -> None:
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "JEV_API_KEY"):
        monkeypatch.setenv(key, "fake-secret-value")
    env = live_probes.build_scrubbed_env(tmp_path, include_network=False)
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "JEV_API_KEY"):
        assert key not in env
    assert env["HOME"] == str(tmp_path)
    assert env["FRACTALPUS_OPS_DIR"] == str(tmp_path / ".ops")
    assert env["FRACTALPUS_SHIFTS_DIR"] == str(tmp_path / ".ops" / "shifts")

    env_net = live_probes.build_scrubbed_env(tmp_path, include_network=True)
    assert env_net["JEV_API_KEY"] == "fake-secret-value"


def test_timeout_kill_helper() -> None:
    timed_out, rc, _stdout, _stderr = live_probes.run_subprocess_with_timeout(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        timeout_s=0.1,
    )
    assert timed_out is True
    assert rc is None


def test_run_live_probes_wall_budget_and_no_ops_writes(tmp_path: Path, monkeypatch) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    isolated_ops = tmp_path / ".ops"
    isolated_shifts = isolated_ops / "shifts"
    isolated_shifts.mkdir(parents=True, exist_ok=True)
    (isolated_ops / "sentinel.json").write_text('{"ok": true}\n', encoding="utf-8")

    # build_scrubbed_env() redirects probes to per-probe temp dirs. Redirecting
    # these env vars to tmp_path/.ops catches any leaked env-based write while
    # avoiding cross-worker pytest-xdist races on the shared checkout's .ops/.
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(isolated_ops))
    monkeypatch.setenv("FRACTALPUS_OPS_RUNTIME_DIR", str(isolated_ops))
    monkeypatch.setenv("FRACTALPUS_SHIFTS_DIR", str(isolated_shifts))

    before = _snapshot_dir(isolated_ops)
    assert "sentinel.json" in before
    report = live_probes.run_live_probes(repo_root=repo_root)
    after = _snapshot_dir(isolated_ops)
    assert before == after
    # Allow CI shared-runner xdist jitter above the 1950ms target budget
    assert report["wall_ms"] < 2500
    assert sum(report["summary"].values()) == 23


def test_format_table_and_cli_invalid_probe(capsys) -> None:
    report = live_probes.run_live_probes(skip_live=True)
    table = live_probes.format_table(report)
    assert "CAPABILITY | STATUS | LATENCY | BUDGET | REMEDIATION" in table
    for spec in live_probes.PROBE_SPECS:
        assert spec.id in table

    rc = live_probes.main(["--probe", "does.not.exist"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "does.not.exist" in err

    rc_json = live_probes.main(["--skip-live", "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["probes"]) == 23


def test_smartscript_pre_pr_verify_consumer_repo_builtin_fallback(tmp_path: Path) -> None:
    consumer_repo = tmp_path / "consumer"
    consumer_repo.mkdir()
    assert not (consumer_repo / ".ops" / "smartscripts").exists()

    skip_report = live_probes.run_live_probes(
        repo_root=consumer_repo,
        skip_live=True,
        probe_ids=["smartscript.pre_pr_verify"],
    )
    assert skip_report["probes"][0]["status"] == "PRESENT_ONLY"

    live_report = live_probes.run_live_probes(
        repo_root=consumer_repo,
        probe_ids=["smartscript.pre_pr_verify"],
    )
    assert live_report["probes"][0]["status"] == "LIVE_VERIFIED"


def test_smartscript_pre_pr_verify_crlf_and_tamper(tmp_path: Path) -> None:
    import hashlib

    repo = tmp_path / "repo"
    ss_dir = repo / ".ops" / "smartscripts" / "pre-pr-verify"
    ss_dir.mkdir(parents=True)

    lf_content = b"def run():\n    return True\n"
    crlf_content = lf_content.replace(b"\n", b"\r\n")
    expected_sha = hashlib.sha256(lf_content).hexdigest()

    (ss_dir / "v1_script.py").write_bytes(crlf_content)
    (ss_dir / "v1.manifest.json").write_text(
        json.dumps(
            {
                "skill_id": "pre-pr-verify",
                "script_filename": "v1_script.py",
                "script_sha256": expected_sha,
                "manifest_sha256": "0" * 64,
            }
        ),
        encoding="utf-8",
    )

    ok_report = live_probes.run_live_probes(
        repo_root=repo,
        probe_ids=["smartscript.pre_pr_verify"],
    )
    assert ok_report["probes"][0]["status"] == "LIVE_VERIFIED"

    (ss_dir / "v1_script.py").write_bytes(b"def run():\n    return False\n")
    bad_report = live_probes.run_live_probes(
        repo_root=repo,
        probe_ids=["smartscript.pre_pr_verify"],
    )
    assert bad_report["probes"][0]["status"] == "FAILED"
    assert bad_report["probes"][0]["failure_code"] == "SMARTSCRIPT_SHA_MISMATCH"


def test_command_name_and_live_network_flag(capsys) -> None:
    report = live_probes.run_live_probes(
        command_name="fractalpus live-probes",
        skip_live=True,
    )
    assert report["command"] == "fractalpus live-probes"

    rc = live_probes.main(["--live-network", "--skip-live", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["include_network"] is True
