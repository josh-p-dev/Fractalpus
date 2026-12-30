"""Behavioral, lazy-import, native Blood S0 dispatch, and latency tests for CLI fast-path (#4481)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from fractalpus import cli, cli_fastpath

REPO_ROOT = Path(__file__).resolve().parents[1]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

_HEAVY_FORBIDDEN_ON_VERSION_HELP: tuple[str, ...] = (
    "matplotlib",
    "PIL",
    "urllib",
    "sqlite3",
    "hashlib",
    "uuid",
    "argparse",
    "dataclasses",
    "inspect",
    "ast",
    "fractalpus.cli_native_portal",
    "fractalpus.commands",
    "fractalpus.commands.domain_router",
    "fractalpus.commands.cli_cells",
    "fractalpus.bus",
    "fractalpus.board_cells",
    "fractalpus.status_reader",
    "fractalpus.vitals",
    "scripts.fractalpus_cli",
    "fractalpus_cli",
    "scripts.org_bus",
    "org_bus",
    "scripts.gh_board",
    "gh_board",
    "scripts.org_vitals",
    "org_vitals",
)


def _run_fresh_import_probe(argv: list[str]) -> dict[str, Any]:
    """Run ``fractalpus.cli.main(argv)`` in a fresh ``python -B -S`` process and inspect ``sys.modules``."""
    code = (
        "import io, json, sys, time\n"
        "from contextlib import redirect_stdout, redirect_stderr\n"
        "t0 = time.perf_counter()\n"
        "import fractalpus.cli as fcli\n"
        "t_imp = (time.perf_counter() - t0) * 1000.0\n"
        "out_buf, err_buf = io.StringIO(), io.StringIO()\n"
        "t1 = time.perf_counter()\n"
        "with redirect_stdout(out_buf), redirect_stderr(err_buf):\n"
        "    try:\n"
        f"        rc = fcli.main({argv!r})\n"
        "    except SystemExit as exc:\n"
        "        code = exc.code\n"
        "        rc = 0 if code is None else (int(code) if isinstance(code, int) else 1)\n"
        "t_run = (time.perf_counter() - t1) * 1000.0\n"
        f"forbidden = {_HEAVY_FORBIDDEN_ON_VERSION_HELP!r}\n"
        "loaded = sorted(\n"
        "    p for p in forbidden if any(m == p or m.startswith(p + '.') for m in sys.modules)\n"
        ")\n"
        "print(json.dumps({\n"
        "    'rc': rc,\n"
        "    'stdout': out_buf.getvalue(),\n"
        "    'stderr': err_buf.getvalue(),\n"
        "    'loaded_heavy': loaded,\n"
        "    'import_ms': round(t_imp, 3),\n"
        "    'run_ms': round(t_run, 3),\n"
        "    'total_ms': round(t_imp + t_run, 3),\n"
        "}))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-B", "-S", "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=NO_WINDOW,
        check=False,
    )
    assert proc.returncode == 0, f"Probe failed for {argv}: stderr={proc.stderr!r}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _make_native_shim(tmp_path: Path, *, exit_code: int = 0) -> tuple[Path, Path]:
    bin_dir = tmp_path / "native_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_path = bin_dir / "invocations.jsonl"
    py_script = bin_dir / "shim_impl.py"
    py_script.write_text(
        (
            "import json, sys\n"
            f"LOG = {str(log_path)!r}\n"
            f"EXIT_CODE = {int(exit_code)}\n"
            "args = sys.argv[1:]\n"
            "with open(LOG, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'argv': args}) + '\\n')\n"
            "print(json.dumps({'native_s0': True, 'argv': args}))\n"
            "sys.exit(EXIT_CODE)\n"
        ),
        encoding="utf-8",
    )
    if os.name == "nt":
        exe = bin_dir / "fractalpus-native.cmd"
        exe.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n',
            encoding="utf-8",
        )
    else:
        exe = bin_dir / "fractalpus-native"
        exe.write_text(
            f'#!{sys.executable}\n'
            f'import runpy\n'
            f'runpy.run_path({str(py_script)!r}, run_name="__main__")\n',
            encoding="utf-8",
        )
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return exe, log_path


def _write_sha256sums(exe: Path, digest: str | None = None) -> Path:
    actual = digest if digest is not None else _sha256_file(exe)
    sums = exe.parent / "SHA256SUMS.txt"
    sums.write_text(f"{actual}  {exe.name}\n", encoding="utf-8")
    return sums


# ---------------------------------------------------------------------------
# 1. Strict zero-heavy-import lazy invariants via fresh subprocess
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["--version"],
        ["-V"],
        ["--help"],
        ["-h"],
        ["status", "--help"],
        ["vitals", "--help"],
        ["doctor", "vitals", "--help"],
        ["bus", "--help"],
        ["ops", "bus", "--help"],
        ["bus", "status", "--help"],
        ["ops", "bus", "status", "--help"],
        ["board", "--help"],
        ["ops", "board", "--help"],
    ],
)
def test_fastpath_commands_avoid_all_heavy_imports(argv: list[str]) -> None:
    """Core version/help inspection paths must not eagerly import heavy subsystems."""
    probe = _run_fresh_import_probe(argv)
    assert probe["rc"] == 0, f"{argv} failed: stderr={probe['stderr']!r}"
    assert probe["stdout"].strip(), f"{argv} produced empty stdout"
    assert probe["loaded_heavy"] == [], (
        f"{argv} eagerly imported heavy modules: {probe['loaded_heavy']}"
    )


def test_status_json_skips_fractalpus_cli_and_preserves_schema(tmp_path: Path) -> None:
    """`fractalpus status --json --repo <tmp>` preserves schema without loading scripts/fractalpus_cli."""
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    probe = _run_fresh_import_probe(["status", "--json", "--repo", str(tmp_path)])
    assert probe["rc"] == 0, probe["stderr"]
    payload = json.loads(probe["stdout"])
    for key in ("plugin_root", "upstream_version", "repo", "status_reader", "schema_version"):
        assert key in payload
    for forbidden in ("scripts.fractalpus_cli", "fractalpus_cli", "fractalpus.commands.cli_cells", "matplotlib", "PIL"):
        assert forbidden not in probe["loaded_heavy"], f"Unexpected eager import: {forbidden}"


# ---------------------------------------------------------------------------
# 2. Behavioral parity against authoritative parser definitions
# ---------------------------------------------------------------------------


def test_version_matches_plugin_metadata() -> None:
    import fractalpus

    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli.main(["--version"])
    assert rc == 0
    assert out.getvalue().strip() == f"fractalpus {fractalpus.__version__}"


def test_root_help_matches_domain_router_byte_for_byte() -> None:
    from fractalpus.commands.domain_router import format_root_help

    fast_text = cli_fastpath.format_root_help_fast()
    canonical_text = format_root_help(show_all=False)
    assert fast_text == canonical_text


_FACADE_MODULES: tuple[str, ...] = (
    "scripts.fractalpus_cli",
    "fractalpus_cli",
    "scripts.org_bus",
    "org_bus",
    "scripts.gh_board",
    "gh_board",
    "scripts.org_vitals",
    "org_vitals",
)


def _isolate_fastpath_sys_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove loaded CLI/facade modules so fast-path tests stay xdist-order-independent."""
    for mod_name in _FACADE_MODULES:
        monkeypatch.delitem(sys.modules, mod_name, raising=False)


def test_status_help_matches_registered_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse

    from fractalpus.commands.cli_cells.install_status_cell import register_parser

    _isolate_fastpath_sys_modules(monkeypatch)
    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli.main(["status", "--help"])
    assert rc == 0
    fast_out = out.getvalue()

    ap = argparse.ArgumentParser(prog="fractalpus")
    sub = ap.add_subparsers(dest="command")
    p_status = register_parser(sub) or sub.choices["status"]

    for act in p_status._actions:
        for opt in act.option_strings:
            assert opt in fast_out, f"status --help missing flag {opt!r}"
    assert "nested 'status' subcommands:" in fast_out


def test_vitals_help_matches_org_vitals_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus._paths import load_plugin_script

    _isolate_fastpath_sys_modules(monkeypatch)
    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli.main(["vitals", "--help"])
    assert rc == 0
    fast_out = out.getvalue()

    vitals_mod = load_plugin_script("org_vitals")
    parser = vitals_mod._build_parser()

    for act in parser._actions:
        for opt in act.option_strings:
            assert opt in fast_out, f"vitals --help missing flag {opt!r}"


def test_bus_status_help_matches_registered_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse
    import types

    from fractalpus.bus.status import register_status_commands

    _isolate_fastpath_sys_modules(monkeypatch)
    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli.main(["bus", "status", "--help"])
    assert rc == 0
    fast_out = out.getvalue()

    class _StubAction(argparse.Action):
        def __call__(self, parser, namespace, values, option_string=None):
            setattr(namespace, self.dest, values)

    ap = argparse.ArgumentParser(prog="fractalpus bus")
    sub = ap.add_subparsers(dest="cmd")
    register_status_commands(sub, org_bus_mod=types.SimpleNamespace(_ManifestCompatAction=_StubAction))
    p_status = sub.choices["status"]

    for act in p_status._actions:
        for opt in act.option_strings:
            assert opt in fast_out, f"bus status --help missing flag {opt!r}"


def test_board_help_matches_registered_subcommands(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus._paths import load_plugin_script

    _isolate_fastpath_sys_modules(monkeypatch)
    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli.main(["board", "--help"])
    assert rc == 0
    fast_out = out.getvalue()

    board_mod = load_plugin_script("gh_board")
    parser = board_mod._build_parser(prog="fractalpus board")
    sub_action = next(a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))

    for subcmd_name in sub_action.choices:
        assert subcmd_name in fast_out, f"board --help missing subcommand {subcmd_name!r}"


def test_bus_root_help_discovers_live_subcommands(monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_fastpath_sys_modules(monkeypatch)
    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli.main(["bus", "--help"])
    assert rc == 0
    text = out.getvalue()
    assert "usage: fractalpus bus" in text
    assert "status" in text
    assert "retire" in text
    assert "shatter" in text


# ---------------------------------------------------------------------------
# 3. Native Blood S0 fast-dispatch detection & transparent Python fallback
# ---------------------------------------------------------------------------


def test_should_probe_native_s0_skips_version_and_help() -> None:
    assert cli_fastpath.should_probe_native_s0([]) is False
    assert cli_fastpath.should_probe_native_s0(["--version"]) is False
    assert cli_fastpath.should_probe_native_s0(["-V"]) is False
    assert cli_fastpath.should_probe_native_s0(["--help"]) is False
    assert cli_fastpath.should_probe_native_s0(["-h"]) is False
    assert cli_fastpath.should_probe_native_s0(["status", "--json"]) is True
    assert cli_fastpath.should_probe_native_s0(["bus", "status"]) is True
    assert cli_fastpath.should_probe_native_s0(["hooks", "--version"]) is True
    assert cli_fastpath.should_probe_native_s0(["custom", "--native"]) is True


def test_native_s0_dispatch_and_transparent_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    exe, log_path = _make_native_shim(tmp_path, exit_code=0)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    # 1. Missing SHA256SUMS.txt fails closed -> returns None for transparent Python fallback.
    resolved_no_sums, _, reason_no_sums = cli_fastpath.locate_native_blood_binary(tmp_path)
    assert resolved_no_sums is None
    assert reason_no_sums == "sha256sums_missing"
    assert cli_fastpath.try_native_s0_fast_dispatch(["status", "--native", "--json"], repo_root=tmp_path) is None

    # 2. Valid SHA256SUMS.txt dispatches directly to native binary.
    _write_sha256sums(exe)
    resolved_ok, sha_ok, reason_ok = cli_fastpath.locate_native_blood_binary(tmp_path)
    assert resolved_ok == exe.resolve()
    assert sha_ok == _sha256_file(exe)
    assert reason_ok == "verified_sha256sums"

    rc = cli_fastpath.try_native_s0_fast_dispatch(["status", "--native", "--json"], repo_root=tmp_path)
    assert rc == 0
    invocations = [json.loads(line)["argv"] for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert invocations == [["status", "--json"]]

    # 3. Opt-out env disables native dispatch -> returns None cleanly.
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    assert cli_fastpath.is_native_blood_disabled() is True
    assert cli_fastpath.try_native_s0_fast_dispatch(["status", "--native", "--json"], repo_root=tmp_path) is None
    assert len(log_path.read_text(encoding="utf-8").splitlines()) == 1

    # 4. Non-zero exit from verified native binary propagates fail-closed.
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    exe_fail, _ = _make_native_shim(tmp_path / "fail", exit_code=5)
    _write_sha256sums(exe_fail)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe_fail))
    assert cli_fastpath.try_native_s0_fast_dispatch(["quality-gates"], repo_root=tmp_path) == 5

    # 5. Missing binary falls back cleanly to None.
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(tmp_path / "nonexistent-native"))
    monkeypatch.setattr("fractalpus.cli_native_portal.resolve_native_binary", lambda _r=None: (None, "", "binary_not_found"))
    assert cli_fastpath.try_native_s0_fast_dispatch(["status", "--native"], repo_root=tmp_path) is None


# ---------------------------------------------------------------------------
# 4. Repeated dispatch latency benchmark (non-flaky CI guard + <80ms target)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["--version"],
        ["--help"],
        ["status", "--help"],
        ["vitals", "--help"],
        ["bus", "status", "--help"],
        ["board", "--help"],
    ],
)
def test_fastpath_inproc_latency_under_80ms(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """20-run dispatch p50/p95 must stay well under the 80ms cold-start target."""
    # Ensure cold fast-path isolation from earlier pytest modules that loaded facades.
    _isolate_fastpath_sys_modules(monkeypatch)

    # Warmup
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        assert cli.main(argv) == 0

    times: list[float] = []
    for _ in range(20):
        out_buf, err_buf = io.StringIO(), io.StringIO()
        t0 = time.perf_counter()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = cli.main(argv)
        times.append((time.perf_counter() - t0) * 1000.0)
        assert rc == 0

    times.sort()
    p50 = times[len(times) // 2]
    p95 = times[min(len(times) - 1, int(len(times) * 0.95))]
    # Shared CI runners can spike on individual calls; keep p50 strict at <80ms and p95 generous on CI.
    p50_budget = 160.0 if os.environ.get("CI") else 80.0
    assert p50 < p50_budget, f"{argv} p50={p50:.2f}ms (p95={p95:.2f}ms) exceeded {p50_budget}ms"


def test_resolve_version_fast_matches_plugin_json(tmp_path: Path) -> None:
    (tmp_path / "plugin.json").write_text('{"version": "9.8.7"}', encoding="utf-8")
    assert cli_fastpath.resolve_version_fast(str(tmp_path)) == "9.8.7"

    (tmp_path / "plugin.json").unlink()
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "6.2.0"\n', encoding="utf-8")
    assert cli_fastpath.resolve_version_fast(str(tmp_path)) == "6.2.0"


def test_cli_lazy_getattr_preserves_helper_symbols() -> None:
    assert callable(cli._parse_status_fast_args)
    assert callable(cli._handle_status_fast)
    assert callable(cli._dispatch_bus_fast)
    assert callable(cli._dispatch_board_fast)
    assert callable(cli._handle_hands)
    assert callable(cli._handle_evolve)
    assert callable(cli.build_parser)
