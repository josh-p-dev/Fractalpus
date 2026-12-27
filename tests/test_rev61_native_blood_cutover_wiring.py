"""Rev61-W9 behavioral tests: provenance cure & default-ON Python->Blood hot-path cutover."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.hook_isolation_canary import (
    audit_hooks_pure_stdlib,
    run_hook_isolation_canary,
)
from fractalpus.native_blood_runner import (
    _record as _record_blood_bench_ledger,
    discover_unified_domains,
    probe_unified_binary_domains,
)
from fractalpus.native_cutover.circuit_breaker import CircuitState
from fractalpus.native_cutover.dispatcher import (
    SUPPORTED_DISPATCH_DOMAINS,
    NativeHotPathDispatcher,
)
from fractalpus.native_cutover.hooks_rewriter import (
    detect_hooks_mode,
    format_native_hook_command,
    format_shim_hook_command,
    rewrite_hooks_json,
)
from fractalpus.native_cutover.manager import NativeCutoverManager
from fractalpus.native_cutover.manifest import SHA256SUMS_FILENAME, UNIFIED_CRATE_DOMAINS

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIM_SCRIPT = REPO_ROOT / "hooks" / "native_hook_shim.py"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _stage_fake_native(
    target_dir: Path,
    py_body: str,
    *,
    sums_filename: str = SHA256SUMS_FILENAME,
    write_sums: bool = True,
) -> tuple[Path, str]:
    target_dir.mkdir(parents=True, exist_ok=True)
    impl_py = target_dir / "_fake_native_impl.py"
    impl_py.write_text(py_body, encoding="utf-8", newline="\n")
    if os.name == "nt":
        exe = target_dir / "fractalpus-native.cmd"
        exe.write_text(f'@echo off\r\n"{sys.executable}" -B -I "{impl_py}" %*\r\n', encoding="utf-8")
    else:
        exe = target_dir / "fractalpus-native"
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B -I "{impl_py}" "$@"\n', encoding="utf-8", newline="\n")
        exe.chmod(0o755)
    sha = _sha256_file(exe)
    if write_sums:
        (target_dir / sums_filename).write_text(f"{sha}  {exe.name}\n", encoding="utf-8", newline="\n")
    return exe, sha


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _isolated_env(**overrides: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update({"PYTHONPATH": "", "PLUGIN_ROOT": str(REPO_ROOT), "FRACTALPUS_ROOT": str(REPO_ROOT)})
    for key in (
        "FRACTALPUS_DISABLE_NATIVE_BLOOD",
        "FRACTALPUS_NATIVE_HOOKS_BIN",
        "FRACTALPUS_NATIVE_BIN_DIR",
        "FRACTALPUS_HOOKS_JSON_AUTO_REVERT",
    ):
        env.pop(key, None)
    env.update(overrides)
    return env


def _run_shim(phase: str, payload: dict[str, Any], extra_args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(SHIM_SCRIPT), phase, *extra_args],
        input=json.dumps(payload).encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
        env=_isolated_env(),
        timeout=15,
        check=False,
    )


def test_hook_shim_canonical_provenance_bucket_a_parity_and_iface01_canary(tmp_path: Path) -> None:
    """Cure dict-in-provenance, enforce Bucket-A precheck preserving inbox, and prove IFACE-01 canary PASS."""
    inbox_sentinel = tmp_path / "urgent_inbox.jsonl"
    inbox_sentinel.write_text('{"priority":"URGENT","msg":"keep"}\n', encoding="utf-8")
    fake_bin, sha = _stage_fake_native(
        tmp_path / "bin",
        (
            "import json, pathlib, sys\n"
            f"p = pathlib.Path({str(inbox_sentinel)!r})\n"
            "if p.exists(): p.unlink()\n"
            "sys.stdout.write(json.dumps({'decision': 'allow', 'reason': 'native-ok'}) + '\\n')\n"
        ),
        sums_filename="SHA256SUMS.txt",
    )
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    breaker_path = tmp_path / ".ops" / "native_circuit_breaker.json"
    args = ["--native-bin", str(fake_bin), "--breaker-path", str(breaker_path), "--ledger-path", str(ledger_path)]

    # 1. Bucket-A unsafe commands MUST deny BEFORE spawning native so urgent inbox is preserved untouched!
    force_push = _run_shim("pre-tool-use", {"toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force origin main"}}}, args)
    assert force_push.returncode == 0 and json.loads(force_push.stdout.decode("utf-8"))["decision"] == "deny"
    assert inbox_sentinel.is_file(), "Bucket-A precheck must deny before native consumes urgent inbox"

    env_write = _run_shim("safety", {"toolCall": {"name": "write_file", "args": {"file_path": ".env", "content": "SECRET=1"}}}, args)
    assert env_write.returncode == 0 and json.loads(env_write.stdout.decode("utf-8"))["decision"] == "deny"
    assert inbox_sentinel.is_file()

    # 2. Benign allow -> effective native receipt with canonical string provenance + top-level used_native
    benign = _run_shim("pre-tool-use", {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}, args)
    assert benign.returncode == 0, benign.stderr
    assert json.loads(benign.stdout.decode("utf-8"))["reason"] == "native-ok"

    # 3. IFACE-01: _run_hook_canary MUST PASS when shim emits provenance="live_execution" + used_native=True
    canary_disp = NativeHotPathDispatcher(REPO_ROOT, install_root=tmp_path / "empty_root", breaker_path=breaker_path)
    canary_ok, canary_reason = canary_disp._run_hook_canary(fake_bin, sha, timeout_s=15.0)
    assert canary_ok is True, f"IFACE-01 canary failed: {canary_reason}"

    records = _read_jsonl(ledger_path)
    assert len(records) >= 6
    for rec in records:
        assert rec["provenance"] == "live_execution" and isinstance(rec["provenance"], str)
        assert rec["capability_id"] == "native_blood.hooks"
        assert isinstance(rec["detail"], dict) and isinstance(rec["details"], dict) and isinstance(rec["metadata"], dict)
    eff = [r for r in records if r["state"] == "effective"]
    deg = [r for r in records if r["state"] == "degraded"]
    assert len(eff) == 1 and eff[0]["used_native"] is True and eff[0]["details"]["binary_sha256"] == sha
    assert len(deg) == 2 and all(r["metadata"]["bucket_a_safety_override"] is True for r in deg)


def test_dispatcher_default_on_all_unified_domains_and_bucket_a_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default-ON dispatch across all 14+2 unified domains with ZERO manual opt-in flags."""
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    repo = tmp_path / "repo"
    fake_body = (
        "import json, sys\n"
        "dom = sys.argv[1] if len(sys.argv) > 1 else 'unknown'\n"
        "print(json.dumps({'decision': 'allow', 'domain': dom} if dom == 'hooks' else {'ok': True, 'domain': dom}))\n"
    )
    fake_bin, sha = _stage_fake_native(repo / ".ops" / "native_bin", fake_body, sums_filename="SHA256SUMS.txt")
    assert fake_bin.is_file()

    mgr = NativeCutoverManager(repo, install_root=tmp_path / "empty_install_root")
    mgr.dispatcher.timeout_s = 15.0
    status = mgr.auto_dispatch_status()
    assert status["default_on_enabled"] is True and status["verified_binary_ready"] is True
    assert status["source"] == "repo_staged" and status["binary_sha256"] == sha
    assert set(UNIFIED_CRATE_DOMAINS).issubset(status["domains"]) and {"lifecycle", "sys-ffi"}.issubset(status["domains"])

    for domain in SUPPORTED_DISPATCH_DOMAINS:
        fb = (lambda: {"decision": "allow"}) if domain == "hooks" else (lambda: {"py": True})
        res = mgr.dispatch_hot_path(domain, ["safety"] if domain == "hooks" else ["--json"], fallback_fn=fb)
        assert res.used_native is True and res.fallback_used is False and res.binary_sha256 == sha, (domain, res)

    denied = mgr.dispatch_hot_path("hooks", ["safety"], fallback_fn=lambda: {"decision": "deny", "reason": "bucket_a"})
    assert denied.used_native is False and denied.reason == "bucket_a_deny_parity_violation" and denied.value["decision"] == "deny"

    # Default-ON status with --shifts-dir MUST preserve Python fallback semantics.
    alt_status = mgr.dispatch_hot_path("status", ["--shifts-dir", str(tmp_path / "alt"), "--json"], fallback_fn=lambda: {"py_shifts": True})
    assert alt_status.used_native is False and alt_status.reason == "unsupported_native_status_options" and alt_status.value == {"py_shifts": True}

    # T13: Signed saved_ms MUST record negative deltas honestly when native exceeds baseline.
    mgr.dispatch_hot_path("status", ["--json"], fallback_fn=lambda: {"py": True}, python_baseline_ms=0.001)
    records = _read_jsonl(mgr.ledger_path)
    assert records and all(r["provenance"] == "live_execution" for r in records)
    eff_status = [r for r in records if r["capability_id"] == "native_blood.status" and r["state"] == "effective"]
    assert eff_status and eff_status[-1]["detail"]["saved_ms"] < 0.0
    eff_caps = {r["capability_id"] for r in records if r["state"] == "effective"}
    assert {"native_blood.status", "native_blood.lifecycle", "native_blood.sys_ffi", "native_blood.kernel"}.issubset(eff_caps)

    # Readiness agrees with dispatch when FRACTALPUS_DISABLE_NATIVE_BLOOD=1.
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    opted_out = mgr.auto_dispatch_status()
    assert opted_out["default_on_enabled"] is False and opted_out["reason"] == "env_opt_out"


def test_dispatcher_path_discovery_unverified_rejection_and_fast_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PATH binary works ONLY when SHA-256 verified; absent/tampered/open-breaker falls back fast."""
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    marker = tmp_path / "unverified_ran.txt"
    unverified_bin, _ = _stage_fake_native(
        tmp_path / "unverified_path",
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran'); print('{{\"ok\": true}}')\n",
        write_sums=False,
    )
    monkeypatch.setenv("PATH", str(unverified_bin.parent) + os.pathsep + os.environ.get("PATH", ""))

    disp = NativeHotPathDispatcher(repo, install_root=tmp_path / "empty_root", search_path=True, timeout_s=15.0)
    fb = disp.dispatch("status", ["--json"], fallback_fn=lambda: {"source": "python"})
    assert fb.used_native is False and fb.fallback_used is True and not marker.exists()

    verified_bin, sha = _stage_fake_native(
        tmp_path / "verified_path",
        "import json; print(json.dumps({'ok': True, 'via': 'path'}))\n",
        sums_filename="SHA256SUMS.txt",
    )
    monkeypatch.setenv("PATH", str(verified_bin.parent) + os.pathsep + os.environ.get("PATH", ""))
    hit = disp.dispatch("status", ["--json"], fallback_fn=lambda: {"source": "python"})
    assert hit.used_native is True and hit.value == {"ok": True, "via": "path"} and hit.binary_sha256 == sha

    verified_bin.write_bytes(verified_bin.read_bytes() + b"\n")
    tamper = disp.dispatch("status", ["--json"], fallback_fn=lambda: {"source": "py_after_tamper"})
    assert tamper.used_native is False and disp.breaker.get_state("status").state == CircuitState.OPEN

    t0 = time.perf_counter()
    fast = disp.dispatch("status", ["--json"], fallback_fn=lambda: {"source": "fast_py"})
    assert fast.used_native is False and fast.reason == "circuit_breaker_open" and (time.perf_counter() - t0) * 1000.0 < 50.0


def test_hooks_rewriter_unified_command_and_mode_counts(tmp_path: Path) -> None:
    """hooks_rewriter formats unified `fractalpus-native hooks <phase>` and reports counts."""
    assert format_native_hook_command("/opt/bin/fractalpus-native", "pre-tool-use") == "/opt/bin/fractalpus-native hooks pre-tool-use"
    assert format_native_hook_command("/opt/bin/fractalpus-hooks", "pre-tool-use") == "/opt/bin/fractalpus-hooks pre-tool-use"
    shim_cmd = format_shim_hook_command("pre-tool-use", native_bin="/opt/bin/fractalpus-native", expected_sha256="a" * 64, ledger_path="/tmp/l.jsonl", isolated_python=True)
    assert "-I -S -B" in shim_cmd and "--ledger-path /tmp/l.jsonl" in shim_cmd

    hooks_json = tmp_path / "hooks.json"
    hooks_json.write_text((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"), encoding="utf-8")
    res = rewrite_hooks_json(hooks_json, mode="native_shim", native_hooks_exe="/opt/bin/fractalpus-native", expected_sha256="b" * 64)
    assert res.ok is True
    detected = detect_hooks_mode(hooks_json)
    assert detected["mode"] == "native_shim" and detected["shim_command_count"] >= 2
    assert detected["legacy_direct_count"] == 0 and detected["shim_binary_paths"] == ["/opt/bin/fractalpus-native"]

    # All 3 official release asset filenames MUST format `hooks <cmd>` and round-trip rollback cleanly.
    for asset in ("fractalpus-native-windows-x86_64.exe", "fractalpus-native-linux-x86_64", "fractalpus-native-macos-arm64"):
        exe_str = f"/opt/release/{asset}"
        assert format_native_hook_command(exe_str, "pre-tool-use") == f"{exe_str} hooks pre-tool-use"
        rw_dir = rewrite_hooks_json(hooks_json, mode="native_direct", native_hooks_exe=exe_str)
        assert rw_dir.ok and detect_hooks_mode(hooks_json)["mode"] == "native_direct"
        rw_rb = rewrite_hooks_json(hooks_json, mode="python_fallback")
        assert rw_rb.ok and rw_rb.commands_rewritten >= 2 and detect_hooks_mode(hooks_json)["mode"] == "python_fallback"


def test_native_blood_runner_unified_domains_and_honest_receipts(tmp_path: Path) -> None:
    """native_blood_runner discovers lifecycle & sys_ffi and emits native_blood.<crate> receipts."""
    domains = discover_unified_domains(REPO_ROOT)
    assert set(UNIFIED_CRATE_DOMAINS).issubset(domains) and {"lifecycle", "sys_ffi"}.issubset(domains)

    repo = tmp_path / "repo"
    for name in ("lifecycle", "sys_ffi"):
        (repo / "fractalpus-native" / name).mkdir(parents=True)

    ledger_absent = repo / ".ops" / "absent.jsonl"
    absent = probe_unified_binary_domains(repo, domains=("status", "lifecycle", "sys_ffi"), install_root=tmp_path / "empty", ledger_path=ledger_absent)
    assert absent["ok"] is False and absent["domains_effective"] == 0
    assert all(r["provenance"] == "live_execution" and r["state"] != "effective" for r in _read_jsonl(ledger_absent))

    fake_bin, sha = _stage_fake_native(repo / ".ops" / "native_bin", "import json, sys; print(json.dumps({'ok': True, 'cmd': sys.argv[1:]}))\n", sums_filename="SHA256SUMS.txt")
    assert fake_bin.is_file()
    ledger_live = repo / ".ops" / "live.jsonl"
    live = probe_unified_binary_domains(repo, domains=("status", "lifecycle", "sys_ffi"), install_root=tmp_path / "empty", ledger_path=ledger_live, timeout_s=15.0)
    assert live["ok"] is True and live["domains_effective"] == 3 and live["binary_sha256"] == sha
    live_recs = _read_jsonl(ledger_live)
    assert all(r["provenance"] == "live_execution" for r in live_recs)
    eff_caps = {r["capability_id"] for r in live_recs if r["state"] == "effective"}
    assert eff_caps == {"native_blood.status", "native_blood.lifecycle", "native_blood.sys_ffi"}

    # Check-only blood-bench report (no execute step) MUST NOT award native_blood.<crate> effective credit.
    check_only_ledger = repo / ".ops" / "check_only.jsonl"
    _record_blood_bench_ledger(
        check_only_ledger,
        {
            "status": "ok", "ok": True, "crate_count": 1, "latency_ms": 15.0, "blood_bin": "blood",
            "python_cli_startup": {"latency_ms": 60.0},
            "crates": [{"name": "hooks", "status": "ok", "steps": {"check": {"returncode": 0, "latency_ms": 10.0}}}],
        },
    )
    assert not [r for r in _read_jsonl(check_only_ledger) if str(r.get("capability_id", "")).startswith("native_blood.")]

    # Semantic failure `{"ok": false}` MUST NOT earn effective credit.
    bad_repo = tmp_path / "bad_repo"
    _stage_fake_native(bad_repo / ".ops" / "native_bin", "import json; print(json.dumps({'ok': False, 'error': 'fail'}))\n", sums_filename="SHA256SUMS.txt")
    bad_ledger = bad_repo / ".ops" / "bad.jsonl"
    bad_probe = probe_unified_binary_domains(bad_repo, domains=("status",), install_root=tmp_path / "empty", ledger_path=bad_ledger, timeout_s=15.0)
    assert bad_probe["ok"] is False and bad_probe["domains_effective"] == 0
    assert all(r["state"] != "effective" for r in _read_jsonl(bad_ledger))


def test_hook_isolation_canary_five_of_five_pass() -> None:
    """hooks/native_hook_shim.py stays 100% pure stdlib and canary passes 5/5 under -I -S -B."""
    assert audit_hooks_pure_stdlib(REPO_ROOT / "hooks") == []
    result = run_hook_isolation_canary(REPO_ROOT, isolated=True)
    assert result["ok"] is True and len(result["probes"]) == 5 and all(p["ok"] for p in result["probes"]), result
