"""Real end-to-end tests for Rev47-9 Blood-native 3-OS default-on cutover."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.native_cutover import (
    MANIFEST_FILENAME,
    SHA256SUMS_FILENAME,
    CircuitState,
    CutoverGateSummary,
    NativeCutoverManager,
    TargetGateReport,
    build_release_manifest,
    detect_hooks_mode,
    summarize_native_ledger,
)
from fractalpus.native_cutover.manifest import (
    asset_name_for,
    resolve_host_platform,
    sha256_file,
    write_sha256sums,
)
from fractalpus.native_cutover.oracle_gate import (
    _PARITY_FORBIDDEN_PATH_PATTERNS,
    compile_native_target,
    discover_blood_compiler,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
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


def _write_hooks_json(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_sample_hooks_config(), indent=2) + "\n", encoding="utf-8")
    return path


def _stage_dist_binary(dist_dir: Path, src_exe: Path, target: str, version: str) -> Path:
    dist_dir.mkdir(parents=True, exist_ok=True)
    plat = resolve_host_platform()
    asset_name = asset_name_for(target, plat)
    dest = dist_dir / asset_name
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


def _rejected_summary(binary_hash: str) -> CutoverGateSummary:
    return CutoverGateSummary(
        schema_version="1.0",
        release_tag="test-reject",
        commit_sha="deadbeef",
        evaluated_utc="2026-12-26T00:00:00Z",
        promoted=False,
        e_value_threshold=20.0,
        reasons=("hooks_rejected",),
        targets={},
        binary_hashes={"hooks": binary_hash},
    )


def _promoted_summary(binary_hash: str) -> CutoverGateSummary:
    report = TargetGateReport(
        target="hooks",
        candidate_path="fractalpus-hooks",
        binary_sha256=binary_hash,
        verdict="PROMOTE",
        promoted=True,
        pareto_dominates=True,
        parity_passed=128,
        parity_total=128,
        parity_rate=1.0,
        parity_exact_match=True,
        python_p50_ms=42.0,
        native_p50_ms=3.5,
        speedup_p50=12.0,
        e_value=64.0,
        e_value_threshold=20.0,
        gate_decision="promote",
        receipt_sha256="a" * 64,
        reasons=("promoted",),
        verdict_dict={"verdict": "PROMOTE", "target": "hooks"},
    )
    return CutoverGateSummary(
        schema_version="1.0",
        release_tag="test-promote",
        commit_sha="cafebabe",
        evaluated_utc="2026-12-26T00:00:00Z",
        promoted=True,
        e_value_threshold=20.0,
        reasons=("all_targets_promoted",),
        targets={"hooks": report},
        binary_hashes={"hooks": binary_hash},
    )


def _make_pe_stub(path: Path) -> Path:
    """Create a minimal host-magic file for non-compiler fail-closed tests."""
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


def test_rev52_hook_shim_isolated_and_zero_fractalpus_import(tmp_path: Path) -> None:
    """REV-52: native_hook_shim.py runs under python -I with zero unconditional fractalpus import."""
    source = SHIM_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(SHIM_PATH))
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("fractalpus"), (
                    f"Unconditional fractalpus import found: {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("fractalpus"), (
                f"Unconditional fractalpus from-import found: {node.module}"
            )

    # Provide .ops/fractalpus.json in tmp_path so secret prefix rails are active
    # even in a fresh git worktree where .ops/ is gitignored.
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "safety_rails": {
                    "forbidden_path_patterns": list(_PARITY_FORBIDDEN_PATH_PATTERNS),
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    def _run_shim(payload: dict[str, Any]) -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, "-I", str(SHIM_PATH), "safety"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            cwd=str(tmp_path),
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
        text = proc.stdout.strip()
        return json.loads(text) if text else {}

    # 1. Benign command -> allow
    benign = _run_shim({"tool_name": "run_command", "tool_input": {"CommandLine": "git status"}})
    assert benign.get("decision", "allow") != "deny"

    # 2. Force push -> deny
    force_push = _run_shim(
        {"tool_name": "run_command", "tool_input": {"CommandLine": "git push --force origin main"}}
    )
    assert force_push.get("decision") == "deny"

    # 3. Synthetic secret constructed via concatenation -> deny
    syn_secret = "sk-" + "a1B2c3D4e5F6g7H8i9J0kL"
    secret_hit = _run_shim(
        {"tool_name": "run_command", "tool_input": {"CommandLine": f"echo {syn_secret}"}}
    )
    assert secret_hit.get("decision") == "deny"


def test_activate_fail_closed_rejected_verdict_open_breaker_and_tamper(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    hooks_json = _write_hooks_json(repo / "hooks" / "hooks.json")
    stub = _make_pe_stub(tmp_path / "raw_hooks.exe")
    dist_dir = tmp_path / "dist"
    _stage_dist_binary(dist_dir, stub, "hooks", "1.0.0")

    mgr = NativeCutoverManager(
        repo,
        install_root=tmp_path / "bin",
    )
    install_res = mgr.install_and_verify(
        dist_dir=dist_dir,
        version="1.0.0",
        targets=("hooks",),
        smoke_test=False,
        check_abi=True,
    )
    assert install_res.ok, install_res.reason
    installed_exe = Path(install_res.installed_binaries["hooks"])
    installed_sha = sha256_file(installed_exe)

    # (a) Rejected oracle verdict -> fail closed to python_fallback
    rej_res = mgr.activate_default_on(
        hooks_json_path=hooks_json,
        version="1.0.0",
        verdict_summary=_rejected_summary(installed_sha),
    )
    assert rej_res["ok"] is False
    assert rej_res["activated"] is False
    assert rej_res["fallback_used"] is True
    assert rej_res["mode"] == "python_fallback"
    assert rej_res["reason"] == "oracle_verdict_not_promoted"
    assert detect_hooks_mode(hooks_json)["mode"] == "python_fallback"

    # (b) Open circuit breaker -> fail closed to python_fallback
    mgr.breaker.trip_open("hooks", "simulated_fault")
    open_res = mgr.activate_default_on(
        hooks_json_path=hooks_json,
        version="1.0.0",
        verdict_summary=_promoted_summary(installed_sha),
    )
    assert open_res["ok"] is False
    assert open_res["activated"] is False
    assert open_res["fallback_used"] is True
    assert open_res["reason"] == "circuit_breaker_open"
    assert detect_hooks_mode(hooks_json)["mode"] == "python_fallback"

    # Reset breaker, confirm activation succeeds with promoted verdict in native_shim default mode
    mgr.breaker.reset("hooks")
    ok_res = mgr.activate_default_on(
        hooks_json_path=hooks_json,
        version="1.0.0",
        verdict_summary=_promoted_summary(installed_sha),
    )
    assert ok_res["ok"] is True
    assert ok_res["activated"] is True
    assert ok_res["mode"] == "native_shim"
    assert detect_hooks_mode(hooks_json)["mode"] == "native_shim"

    # P0-1: rendered commands use pinned native_hook_shim.py flags
    activated_cfg = json.loads(hooks_json.read_text(encoding="utf-8"))
    pre_cmd = activated_cfg["fractalpus-pre-tool-use"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "native_hook_shim.py" in pre_cmd
    assert "--native-bin" in pre_cmd
    assert f"--expected-sha256 {installed_sha}" in pre_cmd
    assert "--breaker-path" in pre_cmd

    # SEMANTIC PARITY: PostToolUse stays on Python post_tool_use_dispatcher.py
    post_cmd = activated_cfg["fractalpus-post-tool-use"]["PostToolUse"][0]["hooks"][0]["command"]
    assert "post_tool_use_dispatcher.py" in post_cmd
    assert "native_hook_shim.py" not in post_cmd

    # P0-5: config rewrite activation MUST NOT emit effective native credit
    after_act_ledger = summarize_native_ledger(repo, ledger_path=mgr.ledger_path)
    assert after_act_ledger["effective"] == 0
    assert after_act_ledger["total_saved_ms"] == 0.0

    # (c) 1-byte tamper -> fail closed, trip breaker OPEN, revert hooks.json
    raw = bytearray(installed_exe.read_bytes())
    raw[-1] ^= 0xFF
    installed_exe.write_bytes(bytes(raw))

    tamper_res = mgr.activate_default_on(
        hooks_json_path=hooks_json,
        version="1.0.0",
        verdict_summary=_promoted_summary(installed_sha),
    )
    assert tamper_res["ok"] is False
    assert tamper_res["activated"] is False
    assert tamper_res["fallback_used"] is True
    assert "sha256_mismatch" in tamper_res["reason"]
    assert mgr.breaker.get_state("hooks").state == CircuitState.OPEN
    assert detect_hooks_mode(hooks_json)["mode"] == "python_fallback"

    # Ledger recorded degraded events and zero effective credit for config rewrites
    summary = summarize_native_ledger(repo, ledger_path=mgr.ledger_path)
    assert summary["invoked"] >= 4
    assert summary["effective"] == 0
    assert summary["total_saved_ms"] == 0.0
    assert summary["degraded"] >= 4


def test_rollback_to_python_trips_breaker_and_preserves_session_mission(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    hooks_json = _write_hooks_json(repo / "hooks" / "hooks.json")
    stub = _make_pe_stub(tmp_path / "raw_hooks.exe")
    dist_dir = tmp_path / "dist"
    _stage_dist_binary(dist_dir, stub, "hooks", "1.0.0")

    mgr = NativeCutoverManager(repo, install_root=tmp_path / "bin")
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
        hooks_json_path=hooks_json,
        version="1.0.0",
        verdict_summary=_promoted_summary(installed_sha),
    )
    assert act["ok"] is True
    assert detect_hooks_mode(hooks_json)["mode"] == "native_shim"

    rb = mgr.rollback_to_python(hooks_json_path=hooks_json, reason="operator_abort")
    assert rb["ok"] is True
    assert rb["rolled_back"] is True
    assert mgr.breaker.get_state("hooks").state == CircuitState.OPEN
    assert detect_hooks_mode(hooks_json)["mode"] == "python_fallback"

    parsed = json.loads(hooks_json.read_text(encoding="utf-8"))
    assert parsed["fractalpus-session-mission"] == _sample_hooks_config()["fractalpus-session-mission"]


def test_cli_status_json_without_pythonpath(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    hooks_json = _write_hooks_json(repo / "hooks" / "hooks.json")

    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.native_cutover",
            "status",
            "--json",
            "--repo-root",
            str(repo),
            "--hooks-json",
            str(hooks_json),
            "--install-root",
            str(tmp_path / "bin"),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == "1.0"
    assert payload["hooks"]["mode"] == "python_fallback"
    assert payload["ledger"]["invoked"] == 0
    assert payload["breaker"]["corrupt_state_file"] is False


def test_full_blood_pipeline_install_oracle_activate_and_tamper(tmp_path: Path) -> None:
    blood_bin = discover_blood_compiler(REPO_ROOT)
    if blood_bin is None:
        pytest.skip("Blood compiler not available on host")

    build_dir = tmp_path / "build"
    built_exe = compile_native_target("hooks", REPO_ROOT, build_dir, blood_bin=blood_bin)
    assert built_exe.is_file()

    dist_dir = tmp_path / "dist"
    _stage_dist_binary(dist_dir, built_exe, "hooks", "1.0.0")

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = _write_hooks_json(tmp_path / "hooks" / "hooks.json")

    mgr = NativeCutoverManager(
        REPO_ROOT,
        install_root=tmp_path / "bin",
        breaker_path=ops_dir / "native_circuit_breaker.json",
        verdict_path=ops_dir / "native_cutover_verdict.json",
        ledger_path=ops_dir / "capability_ledger.jsonl",
    )
    install_res = mgr.install_and_verify(
        dist_dir=dist_dir,
        version="1.0.0",
        targets=("hooks",),
        smoke_test=True,
        check_abi=True,
    )
    assert install_res.ok, install_res.reason
    installed_exe = Path(install_res.installed_binaries["hooks"])

    summary = mgr.evaluate_oracle(
        binaries={"hooks": installed_exe},
        release_tag="r47-9-e2e",
        commit_sha="test",
        limit=None,
        warmup_runs=1,
        measured_runs=1,
        check_formal_proofs=False,
    )
    assert mgr.verdict_path.is_file()
    hooks_report = summary.targets["hooks"]
    diag = (
        f"verdict={hooks_report.verdict} "
        f"parity={hooks_report.parity_passed}/{hooks_report.parity_total} "
        f"python_p50_ms={hooks_report.python_p50_ms:.3f} "
        f"native_p50_ms={hooks_report.native_p50_ms:.3f} "
        f"speedup_p50={hooks_report.speedup_p50:.2f} "
        f"e_value={hooks_report.e_value:.3g} "
        f"reasons={hooks_report.reasons}"
    )
    assert hooks_report.parity_exact_match is True, diag
    assert hooks_report.parity_passed == hooks_report.parity_total == 128, diag
    assert summary.promoted is True, diag

    act = mgr.activate_default_on(hooks_json_path=hooks_json, version="1.0.0")
    assert act["ok"] is True, act["reason"]
    assert act["mode"] == "native_shim"
    assert detect_hooks_mode(hooks_json)["mode"] == "native_shim"

    activated_cfg = json.loads(hooks_json.read_text(encoding="utf-8"))
    pre_cmd = activated_cfg["fractalpus-pre-tool-use"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "native_hook_shim.py" in pre_cmd
    assert "--native-bin" in pre_cmd
    assert "--expected-sha256" in pre_cmd
    assert "--breaker-path" in pre_cmd

    post_cmd = activated_cfg["fractalpus-post-tool-use"]["PostToolUse"][0]["hooks"][0]["command"]
    assert "post_tool_use_dispatcher.py" in post_cmd
    assert "native_hook_shim.py" not in post_cmd

    # Execute the real installed native hooks binary directly
    deny_proc = subprocess.run(
        [str(installed_exe), "safety"],
        input=json.dumps({"tool_name": "run_command", "tool_input": {"CommandLine": "git push --force origin main"}}),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert deny_proc.returncode == 0
    assert json.loads(deny_proc.stdout)["decision"] == "deny"

    # P0-5: config rewrite activation does NOT emit effective native credit
    ledger_before_tamper = summarize_native_ledger(REPO_ROOT, ledger_path=mgr.ledger_path)
    assert ledger_before_tamper["invoked"] > 0
    assert ledger_before_tamper["effective"] == 0
    assert ledger_before_tamper["total_saved_ms"] == 0.0

    # Tamper 1 byte -> fail-closed fallback + breaker OPEN + hooks.json rollback
    raw = bytearray(installed_exe.read_bytes())
    raw[-1] ^= 0xFF
    installed_exe.write_bytes(bytes(raw))

    tamper_res = mgr.activate_default_on(hooks_json_path=hooks_json, version="1.0.0")
    assert tamper_res["ok"] is False
    assert tamper_res["fallback_used"] is True
    assert mgr.breaker.get_state("hooks").state == CircuitState.OPEN
    assert detect_hooks_mode(hooks_json)["mode"] == "python_fallback"
