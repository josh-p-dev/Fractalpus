"""R53.2 E2E & behavioral tests for unified native Blood binary & Astra P0 cures."""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from typing import Any
import urllib.error

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.native_cutover import (
    ALL_NATIVE_TARGETS,
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    MANIFEST_FILENAME,
    SHA256SUMS_FILENAME,
    UNIFIED_BINARY_TARGET,
    UNIFIED_CRATE_DOMAINS,
    CircuitState,
    CutoverGateSummary,
    DispatchResult,
    NativeBinaryInstaller,
    NativeCutoverManager,
    NativeHotPathDispatcher,
    TargetGateReport,
    build_release_manifest,
    detect_hooks_mode,
    rewrite_hooks_json,
    summarize_native_ledger,
)
from fractalpus.native_cutover.manifest import (
    asset_name_for,
    installed_binary_name,
    resolve_host_platform,
    sha256_file,
    verify_binary_sha256,
    write_sha256sums,
)
from fractalpus.native_cutover.oracle_gate import (
    OracleCutoverGate,
    compile_native_target,
    discover_blood_compiler,
)

SHIM_PATH = REPO_ROOT / "hooks" / "native_hook_shim.py"


def _sample_hooks_config() -> dict[str, Any]:
    return {
        "fractalpus-session-mission": {
            "SessionStart": [
                {
                    "type": "command",
                    "command": "python ./hooks/session_mission_hook.py",
                }
            ]
        },
        "fractalpus-pre-tool-use": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python ./hooks/pre_tool_use_dispatcher.py",
                        }
                    ],
                }
            ]
        },
        "fractalpus-post-tool-use": {
            "PostToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python ./hooks/post_tool_use_dispatcher.py",
                        }
                    ],
                }
            ]
        },
        "fractalpus-pre-invocation": {
            "PreInvocation": [
                {
                    "type": "command",
                    "command": "python ./hooks/pre_invocation_dispatcher.py",
                }
            ]
        },
    }


def _write_hooks_json(path: Path, payload: dict[str, Any] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _sample_hooks_config() if payload is None else payload
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def _make_host_magic_stub(path: Path) -> Path:
    plat = resolve_host_platform()
    if plat == "windows-x86_64":
        data = b"MZ" + b"\x00" * 126
    elif plat == "linux-x86_64":
        data = b"\x7fELF" + b"\x00" * 124
    else:
        data = b"\xcf\xfa\xed\xfe" + b"\x00" * 124
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if os.name != "nt":
        os.chmod(path, 0o755)
    return path


def _stage_dist_binary(dist_dir: Path, src_exe: Path, target: str, version: str) -> Path:
    dist_dir.mkdir(parents=True, exist_ok=True)
    plat = resolve_host_platform()
    dest = dist_dir / asset_name_for(target, plat)
    shutil.copy2(src_exe, dest)
    manifest = build_release_manifest(
        dist_dir,
        version,
        platforms=(plat,),
        targets=(target,),
        require_all=True,
    )
    manifest.write_json(dist_dir / MANIFEST_FILENAME)
    write_sha256sums(manifest.entries, dist_dir / SHA256SUMS_FILENAME)
    return dest


def _target_report(
    target: str,
    binary_hash: str,
    *,
    promoted: bool = True,
    e_value: float = 64.0,
    parity_passed: int = 128,
    parity_total: int = 128,
    parity_rate: float = 1.0,
) -> TargetGateReport:
    return TargetGateReport(
        target=target,
        candidate_path=f"fractalpus-{target}",
        binary_sha256=binary_hash,
        verdict="PROMOTE" if promoted else "REJECT",
        promoted=promoted,
        pareto_dominates=promoted,
        parity_passed=parity_passed,
        parity_total=parity_total,
        parity_rate=parity_rate,
        parity_exact_match=(parity_rate == 1.0 and parity_total > 0),
        python_p50_ms=42.0,
        native_p50_ms=3.5,
        speedup_p50=12.0,
        e_value=e_value,
        e_value_threshold=20.0,
        gate_decision="promote" if promoted else "reject",
        receipt_sha256=hashlib.sha256(f"{target}:{binary_hash}".encode("utf-8")).hexdigest(),
        reasons=("promoted",) if promoted else ("rejected",),
        verdict_dict={"verdict": "PROMOTE" if promoted else "REJECT", "target": target},
    )


def _summary_for_targets(
    targets: dict[str, TargetGateReport],
    *,
    promoted: bool = True,
    release_tag: str = "r53-2-test",
) -> CutoverGateSummary:
    return CutoverGateSummary(
        schema_version="1.0",
        release_tag=release_tag,
        commit_sha="cafebabe",
        evaluated_utc="2026-12-26T00:00:00.000Z",
        promoted=promoted,
        e_value_threshold=20.0,
        reasons=("all_targets_promoted",) if promoted else ("rejected",),
        targets=targets,
        binary_hashes={k: v.binary_sha256 for k, v in targets.items()},
    )


def _write_verified_verdict(
    repo_root: Path,
    verdict_path: Path,
    targets: dict[str, TargetGateReport],
    *,
    promoted: bool = True,
) -> CutoverGateSummary:
    summary = _summary_for_targets(targets, promoted=promoted)
    OracleCutoverGate(repo_root).write_verdict_receipt(summary, verdict_path)
    return summary


# ---------------------------------------------------------------------------
# 1. P0-1: Pinned native_shim default mode
# ---------------------------------------------------------------------------


def test_p0_1_default_mode_renders_pinned_native_shim(tmp_path: Path) -> None:
    hooks_json = _write_hooks_json(tmp_path / "hooks" / "hooks.json")
    stub = _make_host_magic_stub(tmp_path / "fractalpus-hooks.exe")
    sha = sha256_file(stub)
    cb_path = tmp_path / ".ops" / "native_circuit_breaker.json"

    res = rewrite_hooks_json(
        hooks_json,
        native_hooks_exe=stub,
        expected_sha256=sha,
        breaker_path=cb_path,
    )
    assert res.ok is True
    assert res.mode == "native_shim"
    assert res.commands_rewritten == 2
    assert detect_hooks_mode(hooks_json)["mode"] == "native_shim"

    cfg = json.loads(hooks_json.read_text(encoding="utf-8"))
    for section, subkey in (
        ("fractalpus-pre-tool-use", "PreToolUse"),
        ("fractalpus-pre-invocation", "PreInvocation"),
    ):
        entry = cfg[section][subkey][0]
        cmd = entry["hooks"][0]["command"] if "hooks" in entry else entry["command"]
        assert "native_hook_shim.py" in cmd
        assert "--native-bin" in cmd
        assert f"--expected-sha256 {sha}" in cmd
        assert "--breaker-path" in cmd
        assert str(stub) in cmd


# ---------------------------------------------------------------------------
# 2. Semantic parity: PostToolUse JIT/WAL preserved on Python
# ---------------------------------------------------------------------------


def test_semantic_parity_post_tool_use_preserved_and_executes_python(
    tmp_path: Path,
) -> None:
    hooks_json = _write_hooks_json(tmp_path / "hooks" / "hooks.json")
    stub = _make_host_magic_stub(tmp_path / "fractalpus-hooks.exe")
    sha = sha256_file(stub)

    res = rewrite_hooks_json(
        hooks_json,
        native_hooks_exe=stub,
        expected_sha256=sha,
        breaker_path=tmp_path / ".ops" / "native_circuit_breaker.json",
    )
    assert res.ok is True
    assert detect_hooks_mode(hooks_json)["mode"] == "native_shim"

    cfg = json.loads(hooks_json.read_text(encoding="utf-8"))
    post_cmd = cfg["fractalpus-post-tool-use"]["PostToolUse"][0]["hooks"][0]["command"]
    assert "post_tool_use_dispatcher.py" in post_cmd
    assert "native_hook_shim.py" not in post_cmd

    # Execute the preserved PostToolUse dispatcher command against a clean repo cwd
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "hooks" / "post_tool_use_dispatcher.py")],
        input=json.dumps({"tool_name": "read_file", "tool_input": {"Path": "README.md"}}),
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"


# ---------------------------------------------------------------------------
# 3. Decisive E2E regression: tampered binary -> exact rendered hook command
#    under `python -I -S -B` with stripped PYTHONPATH
# ---------------------------------------------------------------------------


def test_e2e_tampered_binary_rendered_hook_command_isolated(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = _write_hooks_json(tmp_path / "hooks" / "hooks.json")

    blood_bin = discover_blood_compiler(REPO_ROOT)
    if blood_bin is not None:
        raw_exe = compile_native_target("hooks", REPO_ROOT, tmp_path / "build", blood_bin=blood_bin)
        smoke = True
    else:
        raw_exe = _make_host_magic_stub(tmp_path / "raw_hooks.exe")
        smoke = False

    dist_dir = tmp_path / "dist"
    _stage_dist_binary(dist_dir, raw_exe, "hooks", "1.0.0")

    mgr = NativeCutoverManager(
        tmp_path,
        install_root=tmp_path / "bin",
        breaker_path=ops_dir / "native_circuit_breaker.json",
        verdict_path=ops_dir / "native_cutover_verdict.json",
        ledger_path=ops_dir / "capability_ledger.jsonl",
    )
    install_res = mgr.install_and_verify(
        dist_dir=dist_dir,
        version="1.0.0",
        targets=("hooks",),
        smoke_test=smoke,
        check_abi=True,
    )
    assert install_res.ok, install_res.reason
    installed_exe = Path(install_res.installed_binaries["hooks"])
    installed_sha = install_res.verified_hashes["hooks"]

    summary = _summary_for_targets({"hooks": _target_report("hooks", installed_sha)})
    act = mgr.activate_default_on(
        hooks_json_path=hooks_json,
        version="1.0.0",
        verdict_summary=summary,
    )
    assert act["ok"] is True, act["reason"]
    assert act["mode"] == "native_shim"

    # Tamper 1 byte of the installed binary on disk
    raw = bytearray(installed_exe.read_bytes())
    raw[-1] ^= 0xFF
    installed_exe.write_bytes(bytes(raw))

    # Extract exact rendered PreToolUse command and replace leading `python` + shim path with isolated invocation
    cfg = json.loads(hooks_json.read_text(encoding="utf-8"))
    rendered_cmd = cfg["fractalpus-pre-tool-use"]["PreToolUse"][0]["hooks"][0]["command"]
    argv = shlex.split(rendered_cmd, posix=(os.name != "nt"))
    # Replace interpreter with sys.executable -I -S -B and point shim to real repo SHIM_PATH
    iso_argv = [sys.executable, "-I", "-S", "-B", str(SHIM_PATH), *argv[2:]]

    env = dict(os.environ)
    env["PYTHONPATH"] = ""

    def _run_raw(payload: bytes) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            iso_argv,
            input=payload,
            capture_output=True,
            cwd=str(tmp_path),
            env=env,
            timeout=15,
            check=False,
        )

    # Benign git status -> ALLOWED
    benign = _run_raw(
        json.dumps({"tool_name": "run_command", "tool_input": {"CommandLine": "git status"}}).encode("utf-8")
    )
    assert benign.returncode == 0, benign.stderr
    benign_out = benign.stdout.decode("utf-8").strip()
    if benign_out:
        assert json.loads(benign_out).get("decision", "allow") != "deny"

    # Force-push -> DENIED
    force_push = _run_raw(
        json.dumps({"tool_name": "run_command", "tool_input": {"CommandLine": "git push --force origin main"}}).encode("utf-8")
    )
    assert force_push.returncode == 0, force_push.stderr
    assert json.loads(force_push.stdout.decode("utf-8"))["decision"] == "deny"

    # Invalid UTF-8 bytes -> DENIED
    bad_utf8 = _run_raw(b"\xff\xfe")
    assert bad_utf8.returncode == 0, bad_utf8.stderr
    assert json.loads(bad_utf8.stdout.decode("utf-8"))["decision"] == "deny"

    # NaN JSON payload -> DENIED
    nan_json = _run_raw(b'{"tool_name": "run_command", "x": NaN}')
    assert nan_json.returncode == 0, nan_json.stderr
    assert json.loads(nan_json.stdout.decode("utf-8"))["decision"] == "deny"

    # Shared breaker tripped OPEN immediately on tamper
    assert mgr.breaker.get_state("hooks").state == CircuitState.OPEN

    # Zero effective native credit emitted
    ledger_summary = summarize_native_ledger(tmp_path, ledger_path=mgr.ledger_path)
    assert ledger_summary["effective"] == 0
    assert ledger_summary["total_saved_ms"] == 0.0


# ---------------------------------------------------------------------------
# 4. P0-2: Oracle & Manager reject empty/partial/stub evidence & non-native bin
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "summary_fn"),
    [
        ("empty_targets", lambda sha: _summary_for_targets({}, promoted=True)),
        (
            "missing_hooks_report",
            lambda sha: _summary_for_targets({"bus_comms": _target_report("bus_comms", sha)}, promoted=True),
        ),
        (
            "low_e_value",
            lambda sha: _summary_for_targets({"hooks": _target_report("hooks", sha, e_value=19.9)}, promoted=True),
        ),
        (
            "partial_parity_rate",
            lambda sha: _summary_for_targets(
                {"hooks": _target_report("hooks", sha, parity_passed=127, parity_total=128, parity_rate=127 / 128)},
                promoted=True,
            ),
        ),
        (
            "zero_parity_total",
            lambda sha: _summary_for_targets(
                {"hooks": _target_report("hooks", sha, parity_passed=0, parity_total=0, parity_rate=1.0)},
                promoted=True,
            ),
        ),
        (
            "hash_mismatch",
            lambda sha: _summary_for_targets({"hooks": _target_report("hooks", "f" * 64)}, promoted=True),
        ),
    ],
)
def test_p0_2_manager_rejects_invalid_oracle_evidence(
    tmp_path: Path, label: str, summary_fn: Any
) -> None:
    hooks_json = _write_hooks_json(tmp_path / "hooks" / "hooks.json")
    stub = _make_host_magic_stub(tmp_path / "raw_hooks.exe")
    dist_dir = tmp_path / "dist"
    _stage_dist_binary(dist_dir, stub, "hooks", "1.0.0")

    mgr = NativeCutoverManager(tmp_path, install_root=tmp_path / "bin")
    install_res = mgr.install_and_verify(
        dist_dir=dist_dir,
        version="1.0.0",
        targets=("hooks",),
        smoke_test=False,
        check_abi=True,
    )
    assert install_res.ok, install_res.reason
    installed_sha = install_res.verified_hashes["hooks"]

    res = mgr.activate_default_on(
        hooks_json_path=hooks_json,
        version="1.0.0",
        verdict_summary=summary_fn(installed_sha),
    )
    assert res["ok"] is False, f"Expected rejection for {label}, got {res}"
    assert res["activated"] is False
    assert res["fallback_used"] is True
    assert detect_hooks_mode(hooks_json)["mode"] == "python_fallback"


def test_p0_2_manager_rejects_non_native_executable(tmp_path: Path) -> None:
    py_script = tmp_path / "not_native.py"
    py_script.write_text("#!/usr/bin/env python3\nprint('hello')\n", encoding="utf-8")
    dist_dir = tmp_path / "dist"
    _stage_dist_binary(dist_dir, py_script, "hooks", "1.0.0")

    mgr = NativeCutoverManager(tmp_path, install_root=tmp_path / "bin")
    install_res = mgr.install_and_verify(
        dist_dir=dist_dir,
        version="1.0.0",
        targets=("hooks",),
        smoke_test=False,
        check_abi=True,
    )
    assert install_res.ok is False
    assert install_res.rolled_back is True


# ---------------------------------------------------------------------------
# 5. P0-3: HALF_OPEN probe completion & missing rollback config
# ---------------------------------------------------------------------------


def test_p0_3_half_open_probe_completion_and_missing_rollback(tmp_path: Path) -> None:
    now = [1000.0]
    hooks_json = _write_hooks_json(tmp_path / "hooks" / "hooks.json")
    stub = _make_host_magic_stub(tmp_path / "raw_hooks.exe")
    dist_dir = tmp_path / "dist"
    _stage_dist_binary(dist_dir, stub, "hooks", "1.0.0")

    mgr = NativeCutoverManager(
        tmp_path,
        install_root=tmp_path / "bin",
        cooldown_seconds=30.0,
    )
    mgr.breaker._clock = lambda: now[0]

    install_res = mgr.install_and_verify(
        dist_dir=dist_dir,
        version="1.0.0",
        targets=("hooks",),
        smoke_test=False,
        check_abi=True,
    )
    assert install_res.ok
    installed_sha = install_res.verified_hashes["hooks"]

    # Trip breaker OPEN and advance past cooldown -> HALF_OPEN probe on next activate
    mgr.breaker.trip_open("hooks", "fault")
    now[0] = 1040.0

    # Failed HALF_OPEN probe re-opens breaker with probe_in_flight=False
    bad_summary = _summary_for_targets({"hooks": _target_report("hooks", installed_sha, promoted=False)}, promoted=False)
    fail_res = mgr.activate_default_on(
        hooks_json_path=hooks_json,
        version="1.0.0",
        verdict_summary=bad_summary,
    )
    assert fail_res["ok"] is False
    state_after_fail = mgr.breaker.get_state("hooks")
    assert state_after_fail.state == CircuitState.OPEN
    assert state_after_fail.probe_in_flight is False

    # Advance past cooldown again -> successful HALF_OPEN probe closes breaker
    now[0] = 1080.0
    good_summary = _summary_for_targets({"hooks": _target_report("hooks", installed_sha, promoted=True)}, promoted=True)
    ok_res = mgr.activate_default_on(
        hooks_json_path=hooks_json,
        version="1.0.0",
        verdict_summary=good_summary,
    )
    assert ok_res["ok"] is True
    state_after_ok = mgr.breaker.get_state("hooks")
    assert state_after_ok.state == CircuitState.CLOSED
    assert state_after_ok.probe_in_flight is False

    # rollback_to_python when hooks.json is missing STILL trips breaker OPEN
    missing_hooks = tmp_path / "does_not_exist" / "hooks.json"
    rb = mgr.rollback_to_python(hooks_json_path=missing_hooks, reason="manual_abort")
    assert rb["ok"] is False
    assert rb["rolled_back"] is False
    assert rb["reason"] == "hooks_json_missing"
    assert mgr.breaker.get_state("hooks").state == CircuitState.OPEN


# ---------------------------------------------------------------------------
# 6. P0-5: Zero rewrites fail closed and emit zero effective credit
# ---------------------------------------------------------------------------


def test_p0_5_zero_rewrites_fail_closed_and_untouched(tmp_path: Path) -> None:
    empty_hooks = _write_hooks_json(tmp_path / "empty_hooks.json", {})
    original_text = empty_hooks.read_text(encoding="utf-8")
    stub = _make_host_magic_stub(tmp_path / "raw_hooks.exe")
    dist_dir = tmp_path / "dist"
    _stage_dist_binary(dist_dir, stub, "hooks", "1.0.0")

    rw = rewrite_hooks_json(
        empty_hooks,
        native_hooks_exe=stub,
        expected_sha256=sha256_file(stub),
        breaker_path=tmp_path / ".ops" / "native_circuit_breaker.json",
    )
    assert rw.ok is False
    assert rw.commands_rewritten == 0
    assert rw.reason == "zero_hooks_rewritten"
    assert empty_hooks.read_text(encoding="utf-8") == original_text

    mgr = NativeCutoverManager(tmp_path, install_root=tmp_path / "bin")
    install_res = mgr.install_and_verify(
        dist_dir=dist_dir,
        version="1.0.0",
        targets=("hooks",),
        smoke_test=False,
        check_abi=True,
    )
    assert install_res.ok
    installed_sha = install_res.verified_hashes["hooks"]

    act = mgr.activate_default_on(
        hooks_json_path=empty_hooks,
        version="1.0.0",
        verdict_summary=_summary_for_targets({"hooks": _target_report("hooks", installed_sha)}),
    )
    assert act["ok"] is False
    assert act["reason"] == "zero_hooks_rewritten"
    assert empty_hooks.read_text(encoding="utf-8") == original_text

    ledger = summarize_native_ledger(tmp_path, ledger_path=mgr.ledger_path)
    assert ledger["effective"] == 0
    assert ledger["total_saved_ms"] == 0.0


# ---------------------------------------------------------------------------
# 7. Unified "native" target in manifest.py & installer.py
# ---------------------------------------------------------------------------


def test_unified_manifest_constants_and_3os_names() -> None:
    assert UNIFIED_BINARY_TARGET == "native"
    assert UNIFIED_BINARY_TARGET in ALL_NATIVE_TARGETS
    assert len(UNIFIED_CRATE_DOMAINS) == len(set(UNIFIED_CRATE_DOMAINS))
    assert all(isinstance(d, str) and d.strip() for d in UNIFIED_CRATE_DOMAINS)
    assert {"hooks", "bus-comms", "autopilot", "kernel"}.issubset(UNIFIED_CRATE_DOMAINS)
    assert asset_name_for("native", "windows-x86_64") == "fractalpus-native-windows-x86_64.exe"
    assert asset_name_for("native", "linux-x86_64") == "fractalpus-native-linux-x86_64"
    assert asset_name_for("native", "macos-arm64") == "fractalpus-native-macos-arm64"
    assert installed_binary_name("native", "windows-x86_64") == "fractalpus-native.exe"
    assert installed_binary_name("native", "linux-x86_64") == "fractalpus-native"
    assert installed_binary_name("native", "macos-arm64") == "fractalpus-native"


def test_verify_binary_sha256_fallback_and_no_fallback_on_mismatch(tmp_path: Path) -> None:
    exe = _make_host_magic_stub(tmp_path / "fractalpus-native.exe")
    good_sha = sha256_file(exe)
    bad_sha = "0" * 64

    primary = tmp_path / SHA256SUMS_FILENAME
    fallback = tmp_path / MAIN_RELEASE_SHA256SUMS_FILENAME
    fallback.write_text(f"{good_sha}  {exe.name}\n", encoding="utf-8")

    # Primary absent -> falls back to SHA256SUMS.txt
    ok_res = verify_binary_sha256(exe, sha256sums_path=primary, fallback_sha256sums_path=fallback)
    assert ok_res.verified is True
    assert ok_res.expected_sha256 == good_sha

    # Primary contains mismatching hash -> MUST NOT fall back!
    primary.write_text(f"{bad_sha}  {exe.name}\n", encoding="utf-8")
    fail_res = verify_binary_sha256(exe, sha256sums_path=primary, fallback_sha256sums_path=fallback)
    assert fail_res.verified is False
    assert fail_res.tampered is True


class _FakeHTTPResponse:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


def _make_mock_opener(routes: dict[str, bytes | Exception]) -> Any:
    class _Opener:
        def open(self, req: Any, timeout: float = 60.0) -> _FakeHTTPResponse:
            url = req.full_url if hasattr(req, "full_url") else str(req)
            entry = routes.get(url)
            if entry is None:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
            if isinstance(entry, Exception):
                raise entry
            return _FakeHTTPResponse(entry)

    return _Opener()


def test_install_unified_from_github_release_primary_fallback_and_mismatch(
    tmp_path: Path,
) -> None:
    plat = resolve_host_platform()
    asset_name = asset_name_for(UNIFIED_BINARY_TARGET, plat)
    exe_src = _make_host_magic_stub(tmp_path / asset_name)
    exe_bytes = exe_src.read_bytes()
    good_sha = hashlib.sha256(exe_bytes).hexdigest()
    base = "https://github.com/josh-p-dev/Fractalpus/releases/download/v1.2.3"

    installer = NativeBinaryInstaller(install_root=tmp_path / "bin1")
    # 1. Success from primary SHA256SUMS.txt
    opener_ok = _make_mock_opener(
        {
            f"{base}/{MAIN_RELEASE_SHA256SUMS_FILENAME}": f"{good_sha}  {asset_name}\n".encode("utf-8"),
            f"{base}/{asset_name}": exe_bytes,
        }
    )
    res_ok = installer.install_unified_from_github_release(
        "1.2.3", opener=opener_ok, smoke_test=False, check_abi=True
    )
    assert res_ok.ok is True, res_ok.reason
    assert res_ok.verified_hashes[UNIFIED_BINARY_TARGET] == good_sha

    # 2. Fallback to fractalpus-native-SHA256SUMS.txt on 404
    installer2 = NativeBinaryInstaller(install_root=tmp_path / "bin2")
    opener_fb = _make_mock_opener(
        {
            f"{base}/{SHA256SUMS_FILENAME}": f"{good_sha}  {asset_name}\n".encode("utf-8"),
            f"{base}/{asset_name}": exe_bytes,
        }
    )
    res_fb = installer2.install_unified_from_github_release(
        "1.2.3", opener=opener_fb, smoke_test=False, check_abi=True
    )
    assert res_fb.ok is True, res_fb.reason

    # 3. Checksum mismatch fails closed and rolls back
    installer3 = NativeBinaryInstaller(install_root=tmp_path / "bin3")
    opener_bad = _make_mock_opener(
        {
            f"{base}/{MAIN_RELEASE_SHA256SUMS_FILENAME}": f"{'0' * 64}  {asset_name}\n".encode("utf-8"),
            f"{base}/{SHA256SUMS_FILENAME}": f"{good_sha}  {asset_name}\n".encode("utf-8"),
            f"{base}/{asset_name}": exe_bytes,
        }
    )
    res_bad = installer3.install_unified_from_github_release(
        "1.2.3", opener=opener_bad, smoke_test=False, check_abi=True
    )
    assert res_bad.ok is False
    assert res_bad.rolled_back is True


# ---------------------------------------------------------------------------
# 8. NativeHotPathDispatcher across all 14 UNIFIED_CRATE_DOMAINS
# ---------------------------------------------------------------------------


def _fake_verify_result(exe: Path, *, ok: bool = True, tampered: bool = False, reason: str = "ok") -> Any:
    sha = sha256_file(exe) if exe.is_file() else ""
    return dataclasses.make_dataclass(
        "FakeVerify",
        [("verified", bool), ("tampered", bool), ("actual_sha256", str), ("reason", str), ("binary_path", str)],
    )(verified=ok, tampered=tampered, actual_sha256=sha, reason=reason, binary_path=str(exe))


def test_dispatcher_all_gates_and_real_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    verdict_path = ops_dir / "native_cutover_verdict.json"
    ledger_path = ops_dir / "capability_ledger.jsonl"
    cb_path = ops_dir / "native_circuit_breaker.json"

    dispatcher = NativeHotPathDispatcher(
        tmp_path,
        install_root=tmp_path / "bin",
        breaker_path=cb_path,
        verdict_path=verdict_path,
        ledger_path=ledger_path,
        timeout_s=2.0,
    )

    # Gate 1: env opt-out -> fallback, zero effective credit
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    opt_out = dispatcher.dispatch("status", ["summary"], fallback_fn=lambda: {"py": True})
    assert opt_out.used_native is False
    assert opt_out.fallback_used is True
    assert opt_out.value == {"py": True}
    assert opt_out.reason == "env_opt_out"
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)

    # Gate 3a: missing binary -> fallback, zero effective credit
    missing = dispatcher.dispatch("status", ["summary"], fallback_fn=lambda: {"py": 2})
    assert missing.used_native is False
    assert missing.fallback_used is True
    assert missing.value == {"py": 2}

    # Gate 3b: tampered binary -> trips breaker OPEN immediately
    tampered_exe = _make_host_magic_stub(tmp_path / "tampered.exe")
    monkeypatch.setattr(
        dispatcher.installer,
        "resolve_verified_binary",
        lambda target, version=None: (tampered_exe, _fake_verify_result(tampered_exe, ok=False, tampered=True, reason="sha256_mismatch")),
    )
    tamper_res = dispatcher.dispatch("memory", ["search"], fallback_fn=lambda: {"fb": "tamper"})
    assert tamper_res.used_native is False
    assert tamper_res.fallback_used is True
    assert dispatcher.breaker.get_state("memory").state == CircuitState.OPEN

    # Gate 4: unpromoted / low e_value / hash-mismatched oracle receipt
    real_helper = tmp_path / "helper.py"
    real_helper.write_text("import json, sys; print(json.dumps({'ok': True, 'argv': sys.argv[1:]}))\n", encoding="utf-8")
    helper_sha = sha256_file(real_helper)

    monkeypatch.setattr(
        dispatcher.installer,
        "resolve_verified_binary",
        lambda target, version=None: (real_helper, _fake_verify_result(real_helper, ok=True)),
    )
    _write_verified_verdict(
        tmp_path,
        verdict_path,
        {"oracle": _target_report("oracle", helper_sha, e_value=10.0)},
        promoted=True,
    )
    low_e = dispatcher.dispatch("oracle", ["eval"], fallback_fn=lambda: {"fb": "low_e"})
    assert low_e.used_native is False
    assert low_e.fallback_used is True

    # Verify zero effective credit so far
    assert summarize_native_ledger(tmp_path, ledger_path=ledger_path)["effective"] == 0

    # Gate 5 / real execution path across a valid promoted domain (use sys.executable via monkeypatched subprocess)
    _write_verified_verdict(
        tmp_path,
        verdict_path,
        {d: _target_report(d, helper_sha, e_value=64.0) for d in UNIFIED_CRATE_DOMAINS},
        promoted=True,
    )
    real_run = subprocess.run

    def _patched_run(cmd: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and cmd and Path(cmd[0]) == real_helper:
            return real_run([sys.executable, *cmd], **kwargs)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", _patched_run)
    for domain in UNIFIED_CRATE_DOMAINS:
        if domain == "memory":
            dispatcher.breaker.reset("memory")
        res = dispatcher.dispatch(domain, ["ping"], fallback_fn=lambda: {"fb": True})
        assert isinstance(res, DispatchResult)
        assert res.used_native is True, f"{domain} failed: {res}"
        assert res.fallback_used is False
        assert res.elapsed_ms > 0.0
        assert res.value == {"ok": True, "argv": ["ping"]}

    # Corrupt/NaN JSON stdout -> fallback, zero additional effective credit
    bad_helper = tmp_path / "bad_json.py"
    bad_helper.write_text("print('{\"x\": NaN}')\n", encoding="utf-8")
    bad_sha = sha256_file(bad_helper)
    monkeypatch.setattr(
        dispatcher.installer,
        "resolve_verified_binary",
        lambda target, version=None: (bad_helper, _fake_verify_result(bad_helper, ok=True)),
    )
    _write_verified_verdict(
        tmp_path,
        verdict_path,
        {"kernel": _target_report("kernel", bad_sha, e_value=64.0)},
        promoted=True,
    )

    def _patched_bad(cmd: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and cmd and Path(cmd[0]) == bad_helper:
            return real_run([sys.executable, *cmd], **kwargs)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", _patched_bad)
    nan_res = dispatcher.dispatch("kernel", ["tick"], fallback_fn=lambda: {"fb": "nan"})
    assert nan_res.used_native is False
    assert nan_res.fallback_used is True
    assert nan_res.value == {"fb": "nan"}

    final_ledger = summarize_native_ledger(tmp_path, ledger_path=ledger_path)
    assert final_ledger["effective"] == len(UNIFIED_CRATE_DOMAINS)
