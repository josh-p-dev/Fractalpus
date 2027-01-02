"""Tests for BH-19A (#9591): live ``fractalpus depot search|plan|bench`` pass-through."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.cli_cells import depot_passthrough_cell
from fractalpus.commands.depot_cmd import cmd_depot, register_parser

REPO_ROOT = Path(__file__).resolve().parents[1]
SSDEPOT_SRC = REPO_ROOT.parent / "SSDEPOT" / "src"

_FORBIDDEN_CAP_RE = re.compile(r"\b(HARD_CAP_|MAX_WORKERS|MAX_TABS|clamp_[a-z_]*_concurrency)\b")
_FORBIDDEN_PATH_RE = re.compile(r"(?:[A-Za-z]:\\Users\\|/Users/[A-Za-z0-9._-]+/)")


def _build_depot_parser() -> Any:
    import argparse

    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    register_parser(sub)
    return parser


def _write_temp_pack(tmp_path: Path) -> Path:
    pack_dir = tmp_path / "demo_ns"
    pack_dir.mkdir(parents=True, exist_ok=True)
    pack_file = pack_dir / "hello-pack.json"
    pack_data = {
        "name": "hello-pack",
        "version": "1.0.0",
        "uri": "depot://demo_ns/hello-pack",
        "description": "Synthetic pack fixture for BH-19A passthrough verification.",
        "tags": ["demo", "passthrough"],
        "abilities": ["inspect"],
        "steps": [
            {
                "id": "step_a",
                "action": "noop",
                "description": "First synthetic step",
            }
        ],
    }
    pack_file.write_text(json.dumps(pack_data, indent=2), encoding="utf-8")
    return pack_file


def _run_cli(
    args: list[str],
    *,
    extra_pythonpath: list[Path] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    py_parts = [str(REPO_ROOT)]
    if extra_pythonpath:
        py_parts.extend(str(p) for p in extra_pythonpath)
    existing = env.get("PYTHONPATH")
    if existing:
        py_parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(py_parts)
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _install_fake_depot_bridge(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    main_fn: Any,
) -> None:
    module_path = f"smartscript_depot.bridge.{action}_cli"
    fake_mod = types.ModuleType(module_path)
    fake_mod.main = main_fn  # type: ignore[attr-defined]
    real_import = depot_passthrough_cell.importlib.import_module

    def _patched_import(name: str, package: str | None = None) -> Any:
        if name == module_path:
            return fake_mod
        return real_import(name, package)

    monkeypatch.setattr(depot_passthrough_cell.importlib, "import_module", _patched_import)


@pytest.mark.parametrize("action", ["search", "plan", "bench"])
def test_parser_registers_and_dispatches_help_via_passthrough(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    seen: list[list[str]] = []

    def _fake_main(argv: list[str]) -> int:
        seen.append(list(argv))
        print(f"usage: fractalpus depot {action} [--help]")
        raise SystemExit(0)

    _install_fake_depot_bridge(monkeypatch, action, _fake_main)
    parser = _build_depot_parser()
    args = parser.parse_args(["depot", action, "--help"])
    rc = cmd_depot(args)
    assert rc == 0
    assert seen == [["--help"]]


@pytest.mark.parametrize("action", ["search", "plan", "bench"])
def test_missing_or_older_depot_module_human_and_json_no_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    def _raise_missing(name: str, package: str | None = None) -> Any:
        raise ModuleNotFoundError(f"No module named '{name}'")

    monkeypatch.setattr(depot_passthrough_cell.importlib, "import_module", _raise_missing)

    rc_human = depot_passthrough_cell.dispatch_depot_passthrough(action, ["demo"], as_json=False)
    captured_human = capsys.readouterr()
    assert rc_human == 1
    assert "smartscript-depot >= 0.30.0" in captured_human.err
    assert "Traceback" not in captured_human.err
    assert "Traceback" not in captured_human.out

    rc_json = depot_passthrough_cell.dispatch_depot_passthrough(action, ["demo"], as_json=True)
    captured_json = capsys.readouterr()
    assert rc_json == 1
    payload = json.loads(captured_json.out)
    assert payload["ok"] is False
    assert payload["error_type"] == "DepotPassthroughUnavailable"
    assert payload["command"] == action
    assert "0.30.0" in payload["hint"]
    assert "Traceback" not in captured_json.out
    assert "Traceback" not in captured_json.err


@pytest.mark.parametrize("action", ["search", "plan", "bench"])
def test_failing_underlying_cli_propagates_nonzero_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    def _fake_fail(argv: list[str]) -> int:
        if "--bad-flag" in argv:
            raise SystemExit(2)
        return 7

    _install_fake_depot_bridge(monkeypatch, action, _fake_fail)
    assert depot_passthrough_cell.dispatch_depot_passthrough(action, ["--bad-flag"]) == 2
    assert depot_passthrough_cell.dispatch_depot_passthrough(action, ["target"]) == 7


def test_hygiene_and_no_invented_caps_in_owned_files() -> None:
    for rel in (
        "fractalpus/commands/depot_cmd.py",
        "fractalpus/commands/cli_cells/depot_passthrough_cell.py",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert _FORBIDDEN_CAP_RE.search(text) is None, f"INVENTED_CAP found in {rel}"
        assert _FORBIDDEN_PATH_RE.search(text) is None, f"Machine-local path found in {rel}"


def test_live_subprocess_search_plan_bench_with_temp_pack(tmp_path: Path) -> None:
    if not SSDEPOT_SRC.is_dir():
        pytest.skip("Sibling SSDEPOT/src checkout not present in this environment.")

    pack_file = _write_temp_pack(tmp_path)
    packs_dir = pack_file.parent

    # search --json & human
    res_search_json = _run_cli(
        ["depot", "search", "--packs-dir", str(packs_dir), "--json", "hello"],
        extra_pythonpath=[SSDEPOT_SRC],
    )
    assert res_search_json.returncode == 0, res_search_json.stderr
    search_data = json.loads(res_search_json.stdout)
    assert search_data["match_count"] >= 1
    assert any("hello-pack" in r["uri"] for r in search_data["results"])

    res_search_human = _run_cli(
        ["depot", "search", "--packs-dir", str(packs_dir), "hello"],
        extra_pythonpath=[SSDEPOT_SRC],
    )
    assert res_search_human.returncode == 0, res_search_human.stderr
    assert "hello-pack" in res_search_human.stdout

    # plan --json & human
    res_plan_json = _run_cli(
        ["depot", "plan", "--json", str(pack_file)],
        extra_pythonpath=[SSDEPOT_SRC],
    )
    assert res_plan_json.returncode == 0, res_plan_json.stderr
    plan_data = json.loads(res_plan_json.stdout)
    assert plan_data["schema_version"] == "depot.plan.v1"

    res_plan_human = _run_cli(
        ["depot", "plan", str(pack_file)],
        extra_pythonpath=[SSDEPOT_SRC],
    )
    assert res_plan_human.returncode == 0, res_plan_human.stderr
    assert "hello-pack" in res_plan_human.stdout

    # bench --json & human
    res_bench_json = _run_cli(
        ["depot", "bench", "--iterations", "1", "--warmup", "0", "--json", str(pack_file)],
        extra_pythonpath=[SSDEPOT_SRC],
    )
    assert res_bench_json.returncode == 0, res_bench_json.stderr
    bench_data = json.loads(res_bench_json.stdout)
    assert bench_data["schema_version"] == "depot.bench.v1"
    assert "cold_load" in bench_data["phases"]

    res_bench_human = _run_cli(
        ["depot", "bench", "--iterations", "1", "--warmup", "0", str(pack_file)],
        extra_pythonpath=[SSDEPOT_SRC],
    )
    assert res_bench_human.returncode == 0, res_bench_human.stderr
    assert "cold_load" in res_bench_human.stdout
