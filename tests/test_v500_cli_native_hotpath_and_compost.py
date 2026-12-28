"""Behavioral tests for v5.0.0 CLI native hot-path portal, command composting, and doctor_cells."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus import cli, cli_native_portal, doctor, doctor_cells
from fractalpus.commands import architect_cmd, mcp_cmd, status_cmd
from fractalpus.native_cutover.dispatcher import NativeHotPathDispatcher

REPO_ROOT = Path(__file__).resolve().parents[1]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _make_native_shim(
    tmp_path: Path,
    *,
    exit_code: int = 0,
    version_str: str = "fractalpus-native 5.0.0-test",
) -> tuple[Path, Path]:
    """Create a real executable native binary shim and return (exe_path, log_path)."""
    bin_dir = tmp_path / "native_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_path = bin_dir / "invocations.jsonl"
    py_script = bin_dir / "shim_impl.py"
    py_script.write_text(
        (
            "import json, sys\n"
            f"LOG = {str(log_path)!r}\n"
            f"EXIT_CODE = {int(exit_code)}\n"
            f"VERSION = {version_str!r}\n"
            "args = sys.argv[1:]\n"
            "with open(LOG, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'argv': args}) + '\\n')\n"
            "if args == ['--version']:\n"
            "    print(VERSION)\n"
            "    sys.exit(EXIT_CODE)\n"
            "print(json.dumps({'native_shim': True, 'argv': args}))\n"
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


def _read_invocations(log_path: Path) -> list[list[str]]:
    if not log_path.is_file():
        return []
    return [
        json.loads(line)["argv"]
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _read_ledger_events(ledger_path: Path) -> list[dict[str, Any]]:
    if not ledger_path.is_file():
        return []
    return [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# 1. cli_native_portal.py Zero-Heavy-Import & Fail-Closed SHA-256 Contract
# ---------------------------------------------------------------------------


def test_cli_native_portal_zero_heavy_imports() -> None:
    """Importing fractalpus.cli_native_portal must not pull in heavy stdlib/cutover modules."""
    code = (
        "import json, sys\n"
        "import fractalpus.cli_native_portal\n"
        "loaded = {\n"
        "    'argparse': 'argparse' in sys.modules,\n"
        "    'urllib': any(m == 'urllib' or m.startswith('urllib.') for m in sys.modules),\n"
        "    'native_cutover': 'fractalpus.native_cutover' in sys.modules,\n"
        "}\n"
        "print(json.dumps(loaded))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-S", "-B", "-c", code],
        capture_output=True,
        text=True,
        check=True,
        env=env,
        cwd=str(REPO_ROOT),
    )
    loaded = json.loads(proc.stdout.strip())
    assert loaded == {"argparse": False, "urllib": False, "native_cutover": False}


def test_resolve_native_binary_fail_closed_on_sha256_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe, _ = _make_native_shim(tmp_path)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    # Mismatched SHA-256 must fail closed
    _write_sha256sums(exe, "0" * 64)
    resolved, actual_sha, reason = cli_native_portal.resolve_native_binary(tmp_path)
    assert resolved is None
    assert actual_sha == _sha256_file(exe)
    assert reason == "sha256_mismatch"

    # Matching SHA-256 must succeed
    _write_sha256sums(exe)
    resolved_ok, sha_ok, reason_ok = cli_native_portal.resolve_native_binary(tmp_path)
    assert resolved_ok == exe.resolve()
    assert sha_ok == _sha256_file(exe)
    assert reason_ok == "verified_sha256sums"


@pytest.mark.parametrize("val", ["1", "true", "TRUE", "yes", "on", " On "])
def test_is_native_disabled_truthy(monkeypatch: pytest.MonkeyPatch, val: str) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", val)
    assert cli_native_portal.is_native_disabled() is True


@pytest.mark.parametrize("val", ["", "0", "false", "no", "off"])
def test_is_native_disabled_falsy(monkeypatch: pytest.MonkeyPatch, val: str) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", val)
    assert cli_native_portal.is_native_disabled() is False


@pytest.mark.parametrize(
    "argv",
    [
        ["status", "--verify-live"],
        ["status", "--jev"],
        ["status", "--jev=fast"],
        ["status", "--openrouter"],
        ["status", "--deepseek"],
        ["status", "-h"],
        ["status", "--help"],
    ],
)
def test_has_yin_yang_s1_s2_flags_detects_bypass_flags(argv: list[str]) -> None:
    assert cli_native_portal.has_yin_yang_s1_s2_flags(argv) is True
    assert cli_native_portal.has_yin_yang_s1_s2_flags(["status", "--native", "--json"]) is False


# ---------------------------------------------------------------------------
# 2. Real Subprocess Native Hot-Path Intercept & Seamless Fallback
# ---------------------------------------------------------------------------


def test_cli_native_version_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    exe, log_path = _make_native_shim(tmp_path, version_str="fractalpus-native 5.0.0-alpha")
    _write_sha256sums(exe)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    rc = cli.main(["--native-version", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["available"] is True
    assert payload["version"] == "fractalpus-native 5.0.0-alpha"
    assert Path(payload["binary_path"]).resolve() == exe.resolve()
    assert payload["sha256"] == _sha256_file(exe)
    assert payload["reason"] == "verified_sha256sums"
    assert _read_invocations(log_path) == [["--version"]]


@pytest.mark.parametrize("flag", ["--native", "--fast"])
def test_cli_status_native_and_fast_dispatch_and_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    exe, log_path = _make_native_shim(tmp_path)
    _write_sha256sums(exe)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    rc = cli.main(["status", flag, "--json"])
    assert rc == 0
    assert _read_invocations(log_path) == [["status", "--json"]]

    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    events = _read_ledger_events(ledger_path)
    assert len(events) == 2
    assert events[0]["capability_id"] == "native_blood.status"
    assert events[0]["state"] == "invoked"
    assert events[0]["provenance"] == "live_execution"
    assert events[1]["capability_id"] == "native_blood.status"
    assert events[1]["state"] == "effective"
    assert events[1]["provenance"] == "live_execution"
    assert events[1]["parent_event_id"] == events[0]["event_id"]
    assert events[1]["execution_id"] == events[0]["execution_id"]


def test_cli_status_json_without_native_preserves_python_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    exe, log_path = _make_native_shim(tmp_path)
    _write_sha256sums(exe)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))
    monkeypatch.setenv("FRACTALPUS_NATIVE_FIRST", "1")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)

    rc = cli.main(["status", "--json", "--repo", str(tmp_path)])
    assert rc == 0
    assert _read_invocations(log_path) == []
    payload = json.loads(capsys.readouterr().out)
    for key in ("plugin_root", "upstream_version", "repo", "status_reader", "schema_version"):
        assert key in payload


def test_cli_architect_and_mcp_native_dispatch_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    exe_ok, log_ok = _make_native_shim(tmp_path / "ok", exit_code=0)
    _write_sha256sums(exe_ok)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe_ok))

    assert cli.main(["architect", "scan", str(tmp_path), "--native"]) == 0
    assert cli.main(["mcp", "serve", "--native"]) == 0
    assert _read_invocations(log_ok) == [
        ["architect", "scan", str(tmp_path)],
        ["mcp", "serve"],
    ]

    # Non-zero exit from verified native binary propagates fail-closed without Python fallback
    exe_fail, log_fail = _make_native_shim(tmp_path / "fail", exit_code=7)
    _write_sha256sums(exe_fail)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe_fail))

    rc_mcp = cli.main(["mcp", "serve", "--native"])
    assert rc_mcp == 7
    fail_invocations = _read_invocations(log_fail)
    assert fail_invocations == [["mcp", "serve"]]

    events = _read_ledger_events(tmp_path / ".ops" / "capability_ledger.jsonl")
    degraded = [e for e in events if e["capability_id"] == "native_blood.mcp" and e["state"] == "degraded"]
    assert degraded
    assert degraded[-1]["metadata"]["fallback_reason"] == "native_exit_7"

    # Missing binary or OSError still returns None so Python fallback can run
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(tmp_path / "missing" / "fractalpus-native"))
    monkeypatch.setattr(cli_native_portal, "resolve_native_binary", lambda _r=None: (None, "", "binary_not_found"))
    assert cli_native_portal.try_native_cli_hotpath(["mcp", "serve", "--native"], repo_root=tmp_path) is None

    monkeypatch.setattr(cli_native_portal, "resolve_native_binary", lambda _r=None: (exe_fail, "a" * 64, "verified_sha256sums"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(OSError("spawn failed")))
    assert cli_native_portal.try_native_cli_hotpath(["mcp", "serve", "--native"], repo_root=tmp_path) is None


@pytest.mark.parametrize(
    ("argv", "expected_forwarded"),
    [
        (["quality-gates"], ["quality-gates"]),
        (["architect", "scan", "--native"], ["architect", "scan"]),
    ],
)
def test_cli_native_nonzero_exit_fail_closed_no_python_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    expected_forwarded: list[str],
) -> None:
    """Verified native non-zero exit must propagate fail-closed without Python redispatch."""
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    exe, log_path = _make_native_shim(tmp_path, exit_code=2)
    _write_sha256sums(exe)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    rc = cli.main(argv)
    captured = capsys.readouterr()
    assert rc == 2
    assert _read_invocations(log_path) == [expected_forwarded]
    # Python fallback did not execute or emit any stdout/stderr
    assert captured.out == ""
    assert captured.err == ""
    events = _read_ledger_events(tmp_path / ".ops" / "capability_ledger.jsonl")
    degraded = [e for e in events if e["state"] == "degraded"]
    assert degraded
    assert degraded[-1]["metadata"]["fallback_reason"] == "native_exit_2"


def test_cli_hooks_version_native_and_disable_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    exe, log_path = _make_native_shim(tmp_path)
    _write_sha256sums(exe)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)

    assert cli.main(["hooks", "--version"]) == 0
    assert _read_invocations(log_path) == [["hooks", "--version"]]

    # When disabled, native shim is NOT invoked
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    res = cli_native_portal.try_native_cli_hotpath(["hooks", "--version"], repo_root=tmp_path)
    assert res is None
    assert len(_read_invocations(log_path)) == 1


@pytest.mark.parametrize("flag", ["--verify-live", "--jev", "--help"])
def test_yin_yang_flags_never_intercepted_even_with_native_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    exe, log_path = _make_native_shim(tmp_path)
    _write_sha256sums(exe)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))
    monkeypatch.setenv("FRACTALPUS_NATIVE_FIRST", "1")
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)

    assert cli_native_portal.try_native_cli_hotpath(["architect", "scan", flag], repo_root=tmp_path) is None
    assert _read_invocations(log_path) == []


# ---------------------------------------------------------------------------
# 3. Command Module S0 Composting
# ---------------------------------------------------------------------------


def test_command_modules_delegate_to_native_portal_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    exe, log_path = _make_native_shim(tmp_path)
    _write_sha256sums(exe)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)

    # status_cmd.cmd_status with --native / --fast
    ns_status = argparse.Namespace(repo=str(tmp_path), plugins_dir=None, json=True, native=True, fast=False)
    assert status_cmd.cmd_status(ns_status) == 0

    # architect_cmd._dispatch_architect with --native
    assert architect_cmd._dispatch_architect(["scan", str(tmp_path), "--native"]) == 0

    # mcp_cmd.cmd_mcp with FRACTALPUS_NATIVE_FIRST=1
    monkeypatch.setenv("FRACTALPUS_NATIVE_FIRST", "1")
    ns_mcp = argparse.Namespace(mcp_action="serve", repo_root=str(tmp_path), native=False)
    assert mcp_cmd.cmd_mcp(ns_mcp) == 0

    invocations = _read_invocations(log_path)
    assert ["status", "--repo", str(tmp_path), "--json"] in invocations
    assert ["architect", "scan", str(tmp_path)] in invocations
    assert ["mcp", "serve", "--repo-root", str(tmp_path)] in invocations

    # Fallback when native is disabled
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"")))
    assert mcp_cmd.cmd_mcp(ns_mcp) == 0
    assert len(_read_invocations(log_path)) == len(invocations)


# ---------------------------------------------------------------------------
# 4. Strangler-Fig doctor.py -> doctor_cells/** Cellular Invariants
# ---------------------------------------------------------------------------


def test_doctor_and_doctor_cells_structure_and_api() -> None:
    doctor_file = REPO_ROOT / "fractalpus" / "doctor.py"
    cells_dir = REPO_ROOT / "fractalpus" / "doctor_cells"
    assert doctor_file.is_file()
    assert cells_dir.is_dir()

    cell_files = sorted(cells_dir.glob("*.py"))
    assert cell_files, "fractalpus/doctor_cells must contain cell modules"
    assert hasattr(doctor_cells, "CELL_CHECKS")
    assert hasattr(doctor_cells, "build_check_registry")
    registry = doctor_cells.build_check_registry()
    assert registry
    assert all(callable(fn) for fn in registry.values())
    for name in ("CHECK_IDS", "run_doctor", "format_human", "main"):
        assert hasattr(doctor, name), f"fractalpus.doctor missing public API {name}"


def test_doctor_facade_reexports_all_contracts_and_checks() -> None:
    required_exports = (
        "CHECK_IDS",
        "run_doctor",
        "format_human",
        "main",
        "audit_split_brain_parity",
        "audit_topology_parallelism",
        "audit_ghost_hands_readiness",
        "normalize_crlf_receipts",
        "_CHECK_REGISTRY",
    )
    for name in required_exports:
        assert hasattr(doctor, name), f"fractalpus.doctor missing re-export {name}"

    assert doctor.CHECK_IDS
    assert set(doctor._CHECK_REGISTRY) == set(doctor.CHECK_IDS)
    for check_id, fn in doctor._CHECK_REGISTRY.items():
        assert check_id in doctor.CHECK_IDS
        assert callable(fn)
        assert hasattr(doctor, fn.__name__), f"fractalpus.doctor missing check function {fn.__name__}"


def test_doctor_registry_monkeypatch_honored_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel_called: list[Path] = []

    def _custom_check(repo_root: Path, _ctx: dict[str, Any]) -> dict[str, Any]:
        sentinel_called.append(repo_root)
        return doctor._make_check(
            "ops.state_files",
            status="ok",
            symptom="custom live monkeypatch check",
        )

    monkeypatch.setitem(doctor._CHECK_REGISTRY, "ops.state_files", _custom_check)
    report = doctor.run_doctor(repo_root=tmp_path, check="ops.state_files")
    assert sentinel_called == [tmp_path.resolve()]
    assert report["checks"][0]["symptom"] == "custom live monkeypatch check"


def test_doctor_run_ops_state_files_schema(tmp_path: Path) -> None:
    report = doctor.run_doctor(repo_root=tmp_path, check="ops.state_files")
    assert report["schema_version"] == "1.0"
    assert isinstance(report["duration_ms"], (int, float))
    assert report["duration_ms"] >= 0
    assert len(report["checks"]) == 1
    assert report["checks"][0]["id"] == "ops.state_files"


# ---------------------------------------------------------------------------
# 5. Parity-Honesty Ledger & Unified Dispatch Policy SSOT Invariants
# ---------------------------------------------------------------------------


def test_dispatcher_unverified_parity_ledger_honesty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When no oracle parity verdict exists, dispatcher must NOT claim verified/EFFECTIVE."""
    from fractalpus.native_cutover import policy

    assert policy.classify_native_dispatch_effect(
        used_native=True,
        verdict_verified_parity=False,
    ) == ("dispatch_native_unverified", False)
    assert policy.classify_native_dispatch_effect(
        used_native=True,
        verdict_verified_parity=True,
    ) == ("dispatch_native_verified", True)

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    exe, log_path = _make_native_shim(ops_dir)
    _write_sha256sums(exe)
    ledger_path = ops_dir / "capability_ledger.jsonl"

    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    dispatcher = NativeHotPathDispatcher(
        repo_root=tmp_path,
        install_root=tmp_path / "empty_install",
        ledger_path=ledger_path,
        verdict_path=ops_dir / "native_cutover_verdict.json",
        search_path=False,
    )
    assert not dispatcher.verdict_path.exists()

    result = dispatcher.dispatch(
        "status",
        ["--json"],
        fallback_fn=lambda: {"fallback": True},
    )
    assert result.used_native is True
    assert _read_invocations(log_path) == [["status", "--json"]]

    events = _read_ledger_events(ledger_path)
    native_blood_effective = [
        e
        for e in events
        if e.get("kind") == "native_blood" and e.get("state") == "effective"
    ]
    assert native_blood_effective, "expected native_blood dispatch ledger record"
    assert native_blood_effective[-1]["detail"]["verdict_verified_parity"] is False

    organ_events = [
        e
        for e in events
        if e.get("organ_id") == "fractalpus.native_cutover.dispatcher"
        or e.get("capability_id") == "fractalpus.native_cutover.dispatcher"
    ]
    assert organ_events, "expected dispatcher decision-effect ledger record"

    for evt in organ_events:
        detail = evt.get("detail") or {}
        decision_effect = detail.get("decision_effect") or {}
        assert detail.get("action") != "dispatch_native_verified", (
            f"unverified parity dispatch falsely emitted action={detail.get('action')!r}"
        )
        assert evt.get("state") != "effective" and evt.get("event_type") != "effective", (
            "unverified parity dispatch falsely emitted effective=True ledger state"
        )
        assert decision_effect.get("claimed_state") != "EFFECTIVE", (
            f"unverified parity dispatch falsely claimed_state={decision_effect.get('claimed_state')!r}"
        )


def test_dispatch_policy_env_opt_out_consistent_across_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Portal and NativeHotPathDispatcher must share env opt-out semantics."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    exe, log_path = _make_native_shim(ops_dir)
    _write_sha256sums(exe)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    dispatcher = NativeHotPathDispatcher(
        repo_root=tmp_path,
        install_root=tmp_path / "empty_install",
        ledger_path=ops_dir / "capability_ledger.jsonl",
        search_path=False,
    )

    from fractalpus.native_cutover import policy as _policy

    for val in ("1", "true", "YES", " on "):
        monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", val)
        assert cli_native_portal.is_native_disabled() is True
        assert dispatcher.is_env_opted_out() is True
        assert _policy.is_native_blood_disabled() is True
        assert cli_native_portal.try_native_cli_hotpath(["status", "--native"], repo_root=tmp_path) is None
        res = dispatcher.dispatch("status", ["--json"], fallback_fn=lambda: {"fallback": True})
        assert res.used_native is False
        assert res.reason == "env_opt_out"

    for val in ("", "0", "false", "no", "off"):
        monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", val)
        assert cli_native_portal.is_native_disabled() is False
        assert dispatcher.is_env_opted_out() is False
        assert _policy.is_native_blood_disabled() is False

    assert _read_invocations(log_path) == []


def test_dispatch_policy_fail_closed_without_sha256sums_across_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both NativeHotPathDispatcher and cli_native_portal must fail closed without SHA256SUMS.txt."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    exe, log_path = _make_native_shim(ops_dir)
    # Intentionally omit SHA256SUMS.txt — unpinned binaries must NOT be executed.
    assert not (exe.parent / "SHA256SUMS.txt").exists()

    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    dispatcher = NativeHotPathDispatcher(
        repo_root=tmp_path,
        install_root=tmp_path / "empty_install",
        ledger_path=ops_dir / "capability_ledger.jsonl",
        search_path=False,
    )
    disp_result = dispatcher.dispatch(
        "status",
        ["--json"],
        fallback_fn=lambda: {"fallback": True},
    )
    assert disp_result.used_native is False
    assert disp_result.fallback_used is True

    portal_exe, _portal_sha, portal_reason = cli_native_portal.resolve_native_binary(tmp_path)
    assert portal_exe is None, (
        f"cli_native_portal failed open without SHA256SUMS.txt (reason={portal_reason!r})"
    )
    assert _read_invocations(log_path) == []


def test_dispatch_policy_env_binary_resolution_consistent_across_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FRACTALPUS_NATIVE_BIN with valid SHA256SUMS.txt should resolve identically across surfaces."""
    custom_root = tmp_path / "custom_override"
    exe, _ = _make_native_shim(custom_root)
    _write_sha256sums(exe)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    portal_exe, portal_sha, portal_reason = cli_native_portal.resolve_native_binary(tmp_path)
    assert portal_exe == exe.resolve()
    assert portal_sha == _sha256_file(exe)
    assert portal_reason == "verified_sha256sums"

    dispatcher = NativeHotPathDispatcher(
        repo_root=tmp_path,
        install_root=tmp_path / "empty_install",
        ledger_path=ops_dir / "capability_ledger.jsonl",
        search_path=False,
    )
    disp_exe, disp_vr, _source = dispatcher.resolve_verified_unified_binary()
    assert disp_exe is not None and disp_vr.verified, (
        f"NativeHotPathDispatcher ignored FRACTALPUS_NATIVE_BIN={exe} (reason={disp_vr.reason!r})"
    )
    assert disp_exe.resolve() == portal_exe.resolve()
    assert (disp_vr.actual_sha256 or "").lower() == portal_sha.lower()
