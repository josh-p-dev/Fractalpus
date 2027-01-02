"""Behavioral tests for SING-2B (#9719): lazy CLI --help imports & feedback --help exit 0."""

from __future__ import annotations

import json
import subprocess
import sys
import time

import pytest


def _run_py(code: str) -> tuple[int, str, str, float]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return proc.returncode, proc.stdout, proc.stderr, elapsed_ms


def _run_cli(*args: str) -> tuple[int, str, str, float]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return proc.returncode, proc.stdout, proc.stderr, elapsed_ms


@pytest.mark.parametrize(
    ("module_name", "forbidden_modules"),
    [
        (
            "fractalpus.commands.claude_pool_cell",
            [
                "fractalpus.smartscripts.s2_providers.claude_code",
                "fractalpus.infra.subprocess_util",
                "fractalpus.claude_pool",
            ],
        ),
        (
            "fractalpus.commands.quickstart_cmd",
            [
                "fractalpus.onboarding.quickstart_v2",
            ],
        ),
        (
            "fractalpus.commands.feedback_cmd",
            [
                "fractalpus.feedback.submitter",
                "fractalpus.feedback.redactor",
                "fractalpus.feedback.collector",
                "fractalpus.skill_prefs.emergent_interview",
            ],
        ),
    ],
)
def test_command_module_import_skips_heavy_dependencies(
    module_name: str,
    forbidden_modules: list[str],
) -> None:
    """Importing command cells and registering parsers must stay lazy."""
    probe = (
        "import argparse, importlib, json, sys, time; "
        "t0 = time.perf_counter(); "
        f"mod = importlib.import_module({module_name!r}); "
        "p = argparse.ArgumentParser(prog='fractalpus'); "
        "sub = p.add_subparsers(dest='command'); "
        "mod.register_parser(sub); "
        "elapsed_ms = (time.perf_counter() - t0) * 1000.0; "
        f"loaded = [m for m in {forbidden_modules!r} if m in sys.modules]; "
        "print(json.dumps({'elapsed_ms': round(elapsed_ms, 2), 'loaded': loaded}))"
    )
    rc, out, err, _wall_ms = _run_py(probe)
    assert rc == 0, f"probe failed ({module_name}): stderr={err!r}"
    payload = json.loads(out.strip().splitlines()[-1])
    assert payload["loaded"] == [], f"{module_name} eagerly imported: {payload['loaded']}"


@pytest.mark.parametrize(
    ("cmd", "expected_tokens"),
    [
        ("claude-pool", ("status", "readiness", "explain", "run", "audit-pr")),
        ("quickstart", ("--repo", "--non-interactive", "--dry-run", "--force", "--json")),
        ("feedback", ("interview", "draft", "verify", "list", "submit")),
    ],
)
def test_cli_help_exits_zero_and_lists_contract(
    cmd: str,
    expected_tokens: tuple[str, ...],
) -> None:
    """Subprocess ``fractalpus <cmd> --help`` must exit 0 and advertise existing surface."""
    rc, out, err, _elapsed_ms = _run_cli(cmd, "--help")
    assert rc == 0, f"{cmd} --help returned {rc}; stdout={out!r}; stderr={err!r}"
    combined = f"{out}\n{err}"
    for token in expected_tokens:
        assert token in combined, f"missing {token!r} in `{cmd} --help` output"


def test_feedback_short_help_and_subcommands_exit_zero() -> None:
    """``feedback -h`` and every ``feedback <subcommand> --help`` must exit 0."""
    rc_short, out_short, err_short, _ = _run_cli("feedback", "-h")
    assert rc_short == 0, f"feedback -h returned {rc_short}; stderr={err_short!r}"
    assert "interview" in out_short and "submit" in out_short

    for subcmd, flag in (
        ("interview", "--repo-root"),
        ("draft", "--depth"),
        ("verify", "--file"),
        ("list", "--repo-root"),
        ("submit", "--consent-phrase"),
    ):
        rc, out, err, _ = _run_cli("feedback", subcmd, "--help")
        assert rc == 0, f"feedback {subcmd} --help returned {rc}; stderr={err!r}"
        assert flag in out, f"missing {flag!r} in `feedback {subcmd} --help`"
