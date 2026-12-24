"""Comprehensive v3.0.0 Wave-2 CLI hub wiring, smoke, and timing tests."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fractalpus import cli, public_api

REPO_ROOT = Path(__file__).resolve().parents[1]

EXPECTED_TOP_LEVEL_COMMANDS = {
    "autocurriculum",
    "benchmark",
    "blackboard",
    "board",
    "bus",
    "capabilities",
    "capsule",
    "causal-replay",
    "ci",
    "ci-local",
    "contribute",
    "crosscheck",
    "cul",
    "discover",
    "doctor",
    "dogfood",
    "elegance",
    "eval",
    "evolve",
    "experiment-scientist",
    "fleet",
    "gear",
    "graveyard",
    "init",
    "install",
    "jev",
    "jit",
    "live-probes",
    "metrics",
    "models",
    "onboard",
    "oss-shield",
    "peer-review",
    "pheromones",
    "preset",
    "profile",
    "proof-verify",
    "quorum",
    "race",
    "route",
    "rsi",
    "scar",
    "script",
    "shadow-rsi",
    "ship",
    "smartscripts",
    "specialization",
    "status",
    "stigmergy",
    "tablets",
    "team",
    "top",
    "topology",
    "train",
    "upgrade",
    "v3-doctor",
    "v3-status",
    "vitals",
    "watch",
    "wire",
    "worktree",
}

WAVE1_HELP_COMMANDS = [
    ["graveyard", "--help"],
    ["scar", "--help"],
    ["scar", "triage", "--help"],
    ["scar", "draft-repro", "--help"],
    ["smartscripts", "--help"],
    ["pheromones", "--help"],
    ["race", "--help"],
    ["ci", "local", "--help"],
    ["ci", "graph", "--help"],
    ["jev", "receipts", "--help"],
    ["jev", "calibrate", "--help"],
    ["train", "autopilot", "--help"],
    ["train", "release", "--help"],
    ["cul", "web-rag", "--help"],
    ["cul", "scout", "--help"],
    ["cul", "multitab", "--help"],
    ["cul", "probe", "--help"],
    ["cul", "validate-trace", "--help"],
    ["specialization", "select", "--help"],
    ["specialization", "eval", "--help"],
    ["specialization", "scorecard", "--help"],
    ["eval", "--help"],
    ["worktrees", "--help"],
    ["cul", "review-ux", "--help"],
    ["cul", "check-frames", "--help"],
    ["cul", "compare", "--help"],
    ["cul", "digest", "--help"],
    ["rsi", "--help"],
]

WAVE1_JSON_COMMANDS = [
    ["route", "recommend", "--json"],
    ["route", "ledger", "--json"],
    ["route", "budget", "--json"],
    ["capsule", "--json"],
    ["ci", "affected", "--json"],
    ["cul", "defect", "--json"],
    ["cul", "visual-gate", "--json"],
    ["cul", "cdp", "--json"],
    ["cul", "modality", "--json"],
    ["specialization", "propose", "--json"],
    ["v3-status", "--json"],
    ["v3-doctor", "--json"],
    ["live-probes", "--json"],
    ["capabilities", "--verify-live", "--json"],
]


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    env["JEV_API_KEY"] = ""
    return env


def _get_subparser_choices(parser: argparse.ArgumentParser) -> set[str]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices.keys())
    return set()


def test_build_parser_has_all_v3_commands_and_no_cockpit() -> None:
    parser = cli.build_parser()
    choices = _get_subparser_choices(parser)
    assert len(choices) >= 59
    missing = EXPECTED_TOP_LEVEL_COMMANDS - choices
    assert not missing, f"Missing expected v3 top-level subcommands: {sorted(missing)}"
    assert "cockpit" not in choices


def test_cockpit_main_exits_nonzero() -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["cockpit"])
    assert exc.value.code != 0


def test_cul_verify_cockpit_absent() -> None:
    parser = cli.build_parser()
    cul_parser = None
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            cul_parser = action.choices.get("cul")
            break
    assert cul_parser is not None
    cul_choices = _get_subparser_choices(cul_parser)
    assert "verify-cockpit" not in cul_choices

    with pytest.raises(SystemExit) as exc:
        cli.main(["cul", "verify-cockpit"])
    assert exc.value.code != 0


@pytest.mark.parametrize("args", WAVE1_HELP_COMMANDS, ids=lambda a: "_".join(a))
def test_wave1_cli_help_smoke(args: list[str]) -> None:
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", *args],
        cwd=str(REPO_ROOT),
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"{args} failed rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}"
    assert "usage:" in (proc.stdout + proc.stderr).lower()


@pytest.mark.parametrize("args", WAVE1_JSON_COMMANDS, ids=lambda a: "_".join(a))
def test_wave1_cli_json_smoke(args: list[str]) -> None:
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", *args],
        cwd=str(REPO_ROOT),
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode in (0, 1, 2), (
        f"{args} unexpected rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )
    assert "Traceback (most recent call last):" not in proc.stderr


def test_public_api_exports_status_and_doctor() -> None:
    assert "status" in public_api.__all__
    assert "doctor" in public_api.__all__
    assert callable(public_api.status)
    assert callable(public_api.doctor)


def test_cold_cli_timing_sanity() -> None:
    import json

    t0 = time.perf_counter()
    p_status = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", "status", "--json"],
        cwd=str(REPO_ROOT),
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    status_ms = (time.perf_counter() - t0) * 1000.0
    print(f"[timing] status --json: {status_ms:.1f}ms (rc={p_status.returncode})")
    assert status_ms < 5000.0
    assert p_status.returncode == 0
    status_data = json.loads(p_status.stdout)
    assert "status_reader" in status_data
    assert isinstance(status_data["status_reader"], dict)
    assert "read_ms" in status_data

    t1 = time.perf_counter()
    p_caps = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", "capabilities", "--json"],
        cwd=str(REPO_ROOT),
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    caps_ms = (time.perf_counter() - t1) * 1000.0
    print(f"[timing] capabilities --json: {caps_ms:.1f}ms (rc={p_caps.returncode})")
    assert caps_ms < 5000.0
    assert p_caps.returncode == 0
    caps_data = json.loads(p_caps.stdout)
    assert "capability_discovery" in caps_data
    assert isinstance(caps_data["capability_discovery"], dict)

    t2 = time.perf_counter()
    p_doc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", "doctor", "--json"],
        cwd=str(REPO_ROOT),
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    doc_ms = (time.perf_counter() - t2) * 1000.0
    print(f"[timing] doctor --json: {doc_ms:.1f}ms (rc={p_doc.returncode})")
    assert doc_ms < 25000.0
    doc_data = json.loads(p_doc.stdout)
    if "duration_ms" in doc_data:
        assert doc_data["duration_ms"] < 5000.0
    check_names = {c.get("name") for c in doc_data.get("checks", []) if isinstance(c, dict)}
    assert "parity.ops_lock_json" in check_names
    assert "v3_doctor" in doc_data
    if isinstance(doc_data["v3_doctor"], dict) and "duration_ms" in doc_data["v3_doctor"]:
        assert doc_data["v3_doctor"]["duration_ms"] < 5000.0
