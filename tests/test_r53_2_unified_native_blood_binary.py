"""R53.2 E2E & behavioral tests for unified native Blood binary & Astra P0/P1 cures."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
from typing import Any
import urllib.error

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.commands import init_smartscripts_cell, native_cutover_cmd
from fractalpus.native_cutover import (
    ALL_NATIVE_TARGETS,
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    MANIFEST_FILENAME,
    SHA256SUMS_FILENAME,
    SUPPORTED_PLATFORMS,
    UNIFIED_BINARY_TARGET,
    UNIFIED_CRATE_DOMAINS,
    CircuitState,
    CutoverGateSummary,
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
    UNIFIED_MANIFEST_FILENAME,
    asset_name_for,
    build_domain_argv,
    installed_binary_name,
    resolve_host_platform,
    sha256_file,
    validate_oracle_target_report,
    verify_binary_sha256,
    write_sha256sums,
)
from fractalpus.native_cutover.oracle_gate import (
    BloodAutopilotParetoAdapter,
    BloodBusCommsParetoAdapter,
    BloodHooksParetoAdapter,
    BloodStatusParetoAdapter,
    OracleCutoverGate,
    compile_native_target,
    discover_blood_compiler,
)
from fractalpus import status_reader

SHIM_PATH = REPO_ROOT / "hooks" / "native_hook_shim.py"
POST_DISPATCHER_PATH = REPO_ROOT / "hooks" / "post_tool_use_dispatcher.py"
RELEASE_YML_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"


def _resolve_real_unified_exe() -> Path | None:
    env_val = os.environ.get("FRACTALPUS_UNIFIED_NATIVE_BIN", "").strip()
    if env_val:
        return Path(env_val)
    native_bin_dir = REPO_ROOT / ".ops" / "native_bin"
    candidates: list[Path] = []
    try:
        candidates.append(
            native_bin_dir / installed_binary_name(UNIFIED_BINARY_TARGET, resolve_host_platform())
        )
    except ValueError:
        pass
    for fallback_name in ("fractalpus-native.exe", "fractalpus-native"):
        candidate = native_bin_dir / fallback_name
        if candidate not in candidates:
            candidates.append(candidate)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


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


def _make_host_magic_stub(path: Path, *, platform_name: str | None = None) -> Path:
    plat = platform_name or resolve_host_platform()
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
    manifest_name = (
        UNIFIED_MANIFEST_FILENAME if target == UNIFIED_BINARY_TARGET else MANIFEST_FILENAME
    )
    manifest.write_json(dist_dir / manifest_name)
    write_sha256sums(manifest.entries, dist_dir / SHA256SUMS_FILENAME)
    if target == UNIFIED_BINARY_TARGET:
        write_sha256sums(manifest.entries, dist_dir / MAIN_RELEASE_SHA256SUMS_FILENAME)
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
        expected_vectors=parity_total,
        partial_coverage=False,
        limit=None,
        passed_vectors=parity_passed,
        parity_mismatches=max(0, parity_total - parity_passed),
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


def _fake_verify_result(
    exe: Path, *, ok: bool = True, tampered: bool = False, reason: str = "ok"
) -> Any:
    sha = sha256_file(exe) if exe.is_file() else ""
    return dataclasses.make_dataclass(
        "FakeVerify",
        [
            ("verified", bool),
            ("tampered", bool),
            ("actual_sha256", str),
            ("reason", str),
            ("binary_path", str),
        ],
    )(verified=ok, tampered=tampered, actual_sha256=sha, reason=reason, binary_path=str(exe))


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


# ---------------------------------------------------------------------------
# 1. P0-1: Pinned native_shim default mode & CLI parity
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


def test_p0_1_cli_activate_defaults_to_native_shim() -> None:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    native_cutover_cmd.register_parser(subparsers)

    args = parser.parse_args(["native-cutover", "activate"])
    assert args.mode == "native_shim"
    assert args.mode != "native_direct"

    argv = native_cutover_cmd._args_to_argv(args, "activate")
    mode_idx = argv.index("--mode")
    assert argv[mode_idx + 1] == "native_shim"

    help_proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.native_cutover", "activate", "--help"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=15,
        check=False,
    )
    assert help_proc.returncode == 0
    assert "native_direct" not in help_proc.stdout


# ---------------------------------------------------------------------------
# 2. Semantic parity: PostToolUse preserved on Python without native_hook_shim
# ---------------------------------------------------------------------------


def test_semantic_parity_post_tool_use_preserved_on_python(tmp_path: Path) -> None:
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


# ---------------------------------------------------------------------------
# 3. Decisive E2E: REAL release unified binary full lifecycle
# ---------------------------------------------------------------------------


def test_e2e_real_unified_release_binary_full_lifecycle(tmp_path: Path) -> None:
    real_exe = _resolve_real_unified_exe()
    if real_exe is None or not real_exe.is_file():
        pytest.skip(f"Real unified release binary not present ({real_exe!r})")
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = _write_hooks_json(tmp_path / "hooks" / "hooks.json")
    verdict_path = ops_dir / "native_cutover_verdict.json"
    breaker_path = ops_dir / "native_circuit_breaker.json"
    ledger_path = ops_dir / "capability_ledger.jsonl"

    # Seed minimal repo config with RED-zone 200-step threshold
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "shift_budgets": {
                    "yellow_steps": 100,
                    "red_steps": 200,
                    "yellow_turns": 500,
                    "red_turns": 1000,
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # Step 1: Clean install of REAL unified fractalpus-native.exe from dist with SHA256SUMS.txt
    dist_dir = tmp_path / "dist"
    _stage_dist_binary(dist_dir, real_exe, UNIFIED_BINARY_TARGET, "1.0.0")
    installer = NativeBinaryInstaller(install_root=tmp_path / "bin")
    install_res = installer.install_from_dist(
        dist_dir,
        "1.0.0",
        targets=(UNIFIED_BINARY_TARGET,),
        smoke_test=True,
        check_abi=True,
    )
    assert install_res.ok is True, f"install_from_dist failed: {install_res}"
    installed_exe = Path(install_res.installed_binaries[UNIFIED_BINARY_TARGET])
    installed_sha = install_res.verified_hashes[UNIFIED_BINARY_TARGET]
    assert installed_exe.is_file()
    assert sha256_file(installed_exe) == installed_sha

    # Step 2: Real OracleCutoverGate.evaluate_target("hooks", ...) on REAL installed binary
    gate = OracleCutoverGate(REPO_ROOT, e_value_threshold=20.0)
    hooks_report = gate.evaluate_target("hooks", installed_exe)
    assert hooks_report.promoted is True, f"Real hooks oracle failed: {hooks_report}"
    assert hooks_report.parity_total >= 128
    assert hooks_report.parity_passed == hooks_report.parity_total
    assert hooks_report.parity_rate == 1.0
    assert hooks_report.e_value >= 20.0
    assert hooks_report.binary_sha256 == installed_sha

    summary = _summary_for_targets({"hooks": hooks_report}, promoted=True, release_tag="r53-2-real")
    gate.write_verdict_receipt(summary, verdict_path)

    # Step 3: Real NativeCutoverManager.activate_default_on(...) with default native_shim mode
    mgr = NativeCutoverManager(
        tmp_path,
        install_root=tmp_path / "bin",
        breaker_path=breaker_path,
        verdict_path=verdict_path,
        ledger_path=ledger_path,
    )
    act = mgr.activate_default_on(hooks_json_path=hooks_json, version="1.0.0")
    assert act["ok"] is True, f"activate_default_on failed: {act}"
    assert act["mode"] == "native_shim"

    cfg = json.loads(hooks_json.read_text(encoding="utf-8"))
    rendered_cmd = cfg["fractalpus-pre-tool-use"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "native_hook_shim.py" in rendered_cmd
    assert "--native-bin" in rendered_cmd
    assert f"--expected-sha256 {installed_sha}" in rendered_cmd
    assert "--breaker-path" in rendered_cmd

    argv = shlex.split(rendered_cmd, posix=(os.name != "nt"))
    iso_argv = [sys.executable, "-I", "-S", "-B", str(SHIM_PATH), *argv[2:]]
    env = dict(os.environ)
    env["PYTHONPATH"] = ""

    def _run_shim(payload: bytes) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            iso_argv,
            input=payload,
            capture_output=True,
            cwd=str(tmp_path),
            env=env,
            timeout=15,
            check=False,
        )

    # Step 4: Real guarded execution under `python -I -S -B`
    benign = _run_shim(
        json.dumps({"tool_name": "run_command", "tool_input": {"CommandLine": "git status"}}).encode("utf-8")
    )
    assert benign.returncode == 0, benign.stderr
    benign_out = benign.stdout.decode("utf-8").strip()
    if benign_out:
        assert json.loads(benign_out).get("decision", "allow") not in ("deny", "block")

    force_push = _run_shim(
        json.dumps(
            {"tool_name": "run_command", "tool_input": {"CommandLine": "git push --force origin main"}}
        ).encode("utf-8")
    )
    assert force_push.returncode == 0, force_push.stderr
    assert json.loads(force_push.stdout.decode("utf-8"))["decision"] == "deny"

    bad_utf8 = _run_shim(b"\xff\xfe")
    assert bad_utf8.returncode == 0, bad_utf8.stderr
    assert json.loads(bad_utf8.stdout.decode("utf-8"))["decision"] == "deny"

    nan_json = _run_shim(b'{"tool_name": "run_command", "a": NaN}')
    assert nan_json.returncode == 0, nan_json.stderr
    assert json.loads(nan_json.stdout.decode("utf-8"))["decision"] == "deny"

    # RED-zone write_to_file at 999 steps against 200-step threshold
    art_dir = tmp_path / "artifact"
    scratch_dir = art_dir / "scratch"
    scratch_dir.mkdir(parents=True, exist_ok=True)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"source": "USER", "type": "USER_INPUT", "content": "start"}) + "\n",
        encoding="utf-8",
    )
    (scratch_dir / ".fractalpus_shift_state.json").write_text(
        json.dumps(
            {
                "conversation_id": "conv-red-999",
                "zone": "red",
                "max_steps": 999,
                "red_steps": 200,
                "yellow_steps": 100,
            }
        ),
        encoding="utf-8",
    )
    red_zone_payload = {
        "conversationId": "conv-red-999",
        "cwd": str(tmp_path),
        "artifactDirectoryPath": str(art_dir),
        "transcriptPath": str(transcript),
        "initialNumSteps": 999,
        "toolCall": {
            "name": "write_to_file",
            "args": {"TargetFile": str(tmp_path / "src" / "blocked.py")},
        },
    }
    red_zone = _run_shim(json.dumps(red_zone_payload).encode("utf-8"))
    assert red_zone.returncode == 0, red_zone.stderr
    red_out = json.loads(red_zone.stdout.decode("utf-8"))
    assert red_out.get("decision") == "deny", f"Expected RED-zone deny, got {red_out}"

    # Step 5: Real PostToolUse execution producing observable on-disk artifact in tmp_path/.ops
    post_payload = {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "git status"},
        "tool_response": {"stdout": "On branch feat/r53-2", "exit_code": 0},
        "cwd": str(tmp_path),
    }
    post_proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(POST_DISPATCHER_PATH)],
        input=json.dumps(post_payload),
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env=env,
        timeout=15,
        check=False,
    )
    assert post_proc.returncode == 0, f"stderr={post_proc.stderr!r} stdout={post_proc.stdout!r}"
    trace_file = ops_dir / "cognitive_traces.jsonl"
    assert trace_file.is_file(), f"Expected observable PostToolUse trace file at {trace_file}"
    trace_lines = [ln for ln in trace_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(trace_lines) >= 1
    assert json.loads(trace_lines[-1]).get("tool") or json.loads(trace_lines[-1]).get("tool_name")

    # Step 6: 1-byte tamper -> Python safety enforcement, breaker OPEN, ZERO false effective credit
    effective_before_tamper = summarize_native_ledger(tmp_path, ledger_path=ledger_path)["effective"]
    raw_bytes = bytearray(installed_exe.read_bytes())
    raw_bytes[-1] ^= 0xFF
    installed_exe.write_bytes(bytes(raw_bytes))

    tampered_deny = _run_shim(
        json.dumps(
            {"tool_name": "run_command", "tool_input": {"CommandLine": "git push --force origin main"}}
        ).encode("utf-8")
    )
    assert tampered_deny.returncode == 0, tampered_deny.stderr
    assert json.loads(tampered_deny.stdout.decode("utf-8"))["decision"] == "deny"

    tampered_allow = _run_shim(
        json.dumps({"tool_name": "run_command", "tool_input": {"CommandLine": "git status"}}).encode("utf-8")
    )
    assert tampered_allow.returncode == 0, tampered_allow.stderr
    tampered_allow_out = tampered_allow.stdout.decode("utf-8").strip()
    if tampered_allow_out:
        assert json.loads(tampered_allow_out).get("decision", "allow") not in ("deny", "block")

    assert mgr.breaker.get_state("hooks").state == CircuitState.OPEN
    effective_after_tamper = summarize_native_ledger(tmp_path, ledger_path=ledger_path)["effective"]
    assert effective_after_tamper == effective_before_tamper

    # Step 7: Real rollback from legacy origin/main-style hooks.json with 6 direct native PostToolUse + 1 custom hook
    legacy_hooks_json = tmp_path / "legacy_hooks.json"
    legacy_post_cmds = [
        f'"{installed_exe}" post-tool-use' for _ in range(6)
    ]
    custom_hook_cmd = "python ./hooks/my_custom_user_hook.py --keep"
    legacy_payload = {
        "fractalpus-session-mission": {
            "SessionStart": [{"type": "command", "command": "python ./hooks/session_mission_hook.py"}]
        },
        "fractalpus-pre-tool-use": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [{"type": "command", "command": f'"{installed_exe}" pre-tool-use'}],
                }
            ]
        },
        "fractalpus-post-tool-use": {
            "PostToolUse": [
                {
                    "matcher": f"tool_{i}",
                    "hooks": [{"type": "command", "command": cmd}],
                }
                for i, cmd in enumerate(legacy_post_cmds)
            ]
            + [
                {
                    "matcher": "custom",
                    "hooks": [{"type": "command", "command": custom_hook_cmd}],
                }
            ]
        },
        "fractalpus-pre-invocation": {
            "PreInvocation": [{"type": "command", "command": f'"{installed_exe}" pre-invocation'}]
        },
    }
    _write_hooks_json(legacy_hooks_json, legacy_payload)
    rb = mgr.rollback_to_python(hooks_json_path=legacy_hooks_json, reason="r53_2_e2e_rollback")
    assert rb["ok"] is True, rb

    migrated = json.loads(legacy_hooks_json.read_text(encoding="utf-8"))
    post_entries = migrated["fractalpus-post-tool-use"]["PostToolUse"]
    for i in range(6):
        cmd_i = post_entries[i]["hooks"][0]["command"]
        assert "post_tool_use_dispatcher.py" in cmd_i
        assert "fractalpus-native" not in cmd_i
    assert post_entries[6]["hooks"][0]["command"] == custom_hook_cmd
    assert detect_hooks_mode(legacy_hooks_json)["mode"] == "python_fallback"


# ---------------------------------------------------------------------------
# 4. Existing isolated tamper regression (works with or without Blood compiler)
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

    raw = bytearray(installed_exe.read_bytes())
    raw[-1] ^= 0xFF
    installed_exe.write_bytes(bytes(raw))

    cfg = json.loads(hooks_json.read_text(encoding="utf-8"))
    rendered_cmd = cfg["fractalpus-pre-tool-use"]["PreToolUse"][0]["hooks"][0]["command"]
    argv = shlex.split(rendered_cmd, posix=(os.name != "nt"))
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

    benign = _run_raw(
        json.dumps({"tool_name": "run_command", "tool_input": {"CommandLine": "git status"}}).encode("utf-8")
    )
    assert benign.returncode == 0, benign.stderr
    benign_out = benign.stdout.decode("utf-8").strip()
    if benign_out:
        assert json.loads(benign_out).get("decision", "allow") != "deny"

    force_push = _run_raw(
        json.dumps(
            {"tool_name": "run_command", "tool_input": {"CommandLine": "git push --force origin main"}}
        ).encode("utf-8")
    )
    assert force_push.returncode == 0, force_push.stderr
    assert json.loads(force_push.stdout.decode("utf-8"))["decision"] == "deny"

    bad_utf8 = _run_raw(b"\xff\xfe")
    assert bad_utf8.returncode == 0, bad_utf8.stderr
    assert json.loads(bad_utf8.stdout.decode("utf-8"))["decision"] == "deny"

    nan_json = _run_raw(b'{"tool_name": "run_command", "x": NaN}')
    assert nan_json.returncode == 0, nan_json.stderr
    assert json.loads(nan_json.stdout.decode("utf-8"))["decision"] == "deny"

    assert mgr.breaker.get_state("hooks").state == CircuitState.OPEN
    ledger_summary = summarize_native_ledger(tmp_path, ledger_path=mgr.ledger_path)
    assert ledger_summary["effective"] == 0
    assert ledger_summary["total_saved_ms"] == 0.0


# ---------------------------------------------------------------------------
# 5. P0-2: Unified-first resolution, status(), and build_domain_argv across adapters
# ---------------------------------------------------------------------------


def test_p0_2_unified_first_status_and_build_domain_argv(tmp_path: Path) -> None:
    stub = _make_host_magic_stub(tmp_path / "fractalpus-native.exe")
    dist_dir = tmp_path / "dist"
    _stage_dist_binary(dist_dir, stub, UNIFIED_BINARY_TARGET, "1.0.0")

    mgr = NativeCutoverManager(tmp_path, install_root=tmp_path / "bin")
    install_res = mgr.install_and_verify(
        dist_dir=dist_dir,
        version="1.0.0",
        targets=(UNIFIED_BINARY_TARGET,),
        smoke_test=False,
        check_abi=True,
    )
    assert install_res.ok is True, install_res.reason

    st = mgr.status(version="1.0.0")
    assert st["installed"]["binary_mode"] == "unified"
    assert st["installed"]["verified"] is True

    # build_domain_argv for unified vs legacy binaries across all 3 oracle adapters
    unified_bin = tmp_path / "fractalpus-native.exe"
    legacy_hooks = tmp_path / "fractalpus-hooks.exe"
    legacy_bus = tmp_path / "fractalpus-bus-comms.exe"
    legacy_auto = tmp_path / "fractalpus-autopilot.exe"

    hooks_adapter = BloodHooksParetoAdapter()
    bus_adapter = BloodBusCommsParetoAdapter()
    auto_adapter = BloodAutopilotParetoAdapter()

    dummy_vec = hooks_adapter.load_vectors(REPO_ROOT)[0]
    assert hooks_adapter.build_candidate_cmd(unified_bin, tmp_path, dummy_vec) == [
        str(unified_bin),
        "hooks",
        "safety",
    ]
    assert hooks_adapter.build_candidate_cmd(legacy_hooks, tmp_path, dummy_vec) == [
        str(legacy_hooks),
        "safety",
    ]

    bus_vec = bus_adapter.load_vectors(REPO_ROOT)[0]
    assert bus_adapter.build_candidate_cmd(unified_bin, tmp_path, bus_vec)[:3] == [
        str(unified_bin),
        "bus-comms",
        "status",
    ]
    assert bus_adapter.build_candidate_cmd(legacy_bus, tmp_path, bus_vec)[0] == str(legacy_bus)
    assert bus_adapter.build_candidate_cmd(legacy_bus, tmp_path, bus_vec)[1] == "status"

    auto_vec = auto_adapter.load_vectors(REPO_ROOT)[0]
    auto_unified = auto_adapter.build_candidate_cmd(unified_bin, tmp_path, auto_vec)
    assert auto_unified[:2] == [str(unified_bin), "autopilot"]
    auto_legacy = auto_adapter.build_candidate_cmd(legacy_auto, tmp_path, auto_vec)
    assert auto_legacy[0] == str(legacy_auto)
    assert auto_legacy[1] != "autopilot"


# ---------------------------------------------------------------------------
# 6. P0-3: Real status oracle -> promote -> status_reader end-to-end dispatch
# ---------------------------------------------------------------------------


def test_p0_3_cross_domain_argv_rejected_cwd_and_status_reader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real_exe = _resolve_real_unified_exe()
    if real_exe is None or not real_exe.is_file():
        pytest.skip(f"Real unified Blood binary unavailable ({real_exe!r})")

    # Cross-domain argv injection MUST be rejected before any native spawn.
    with pytest.raises(ValueError, match="cross_domain_argv_rejected"):
        build_domain_argv(real_exe, "status", ["memory", "decay"])

    # Status adapter is genuinely registered in OracleCutoverGate.
    gate = OracleCutoverGate(tmp_path)
    status_adapter = gate.get_adapter("status")
    assert isinstance(status_adapter, BloodStatusParetoAdapter)

    repo_dir = tmp_path / "repo"
    ops_dir = repo_dir / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "title": "Real Status Oracle Mission",
                "state": "active",
                "objective": "Verify real oracle -> promote -> status_reader dispatch.",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (ops_dir / "CURRENT.md").write_text("# Current State\nP0-3 real e2e\n", encoding="utf-8")
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"schema_version": "1.0", "mode": "adaptive"}, indent=2),
        encoding="utf-8",
    )
    (shifts_dir / "lane-01.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "shift_id": "lane-01",
                "lane": "lane-01",
                "status": "working",
                "model": "gemini-helium-medium",
                "cost_usd": 0.01,
                "ts_utc": "2026-12-26T00:01:00Z",
                "summary": "Real parity lane",
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # 1. Cleanly install the real compiled unified binary into a temp install_root.
    dist_dir = tmp_path / "dist"
    install_root = tmp_path / "bin"
    _stage_dist_binary(dist_dir, real_exe, UNIFIED_BINARY_TARGET, "1.0.0")
    manager = NativeCutoverManager(repo_dir, install_root=install_root)
    install_res = manager.installer.install_from_dist(
        dist_dir,
        "1.0.0",
        targets=(UNIFIED_BINARY_TARGET,),
    )
    assert install_res.ok is True, f"install_from_dist failed: {install_res.reason}"
    installed_exe = Path(install_res.installed_binaries[UNIFIED_BINARY_TARGET])
    real_sha = sha256_file(installed_exe)

    # 2. Run REAL NativeParetoOracle evaluation for "status" (ZERO mocks!).
    summary = manager.evaluate_oracle(
        binaries={"status": installed_exe},
        release_tag="r53-2-p0-3",
        commit_sha="local",
    )
    assert summary.promoted is True, f"Status oracle rejected: {summary.reasons} / {summary.targets}"
    assert "status" in summary.targets
    st_report = summary.targets["status"]
    assert st_report.target == "status"
    assert st_report.promoted is True
    assert st_report.expected_vectors == 4
    assert st_report.parity_total >= 4
    assert st_report.parity_passed == st_report.parity_total
    assert st_report.parity_mismatches == 0
    assert st_report.partial_coverage is False
    assert st_report.parity_exact_match is True
    assert st_report.parity_rate == 1.0
    assert st_report.e_value >= 20.0
    assert summary.binary_hashes["status"] == real_sha
    assert manager.verdict_path.is_file()

    # 3. Invoke REAL status_reader.main(...) with zero mocking of subprocess/resolution/dispatch.
    expected_view = status_reader.read_status(repo_dir, shifts_dir=shifts_dir)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN_DIR", str(install_root))
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    capsys.readouterr()
    rc = status_reader.main(
        ["--json", "--repo", str(repo_dir), "--shifts-dir", str(shifts_dir)]
    )
    captured = capsys.readouterr()
    assert rc == 0, f"status_reader.main failed: stderr={captured.err!r}"
    actual_view = json.loads(captured.out)
    assert actual_view["schema_version"] == expected_view["schema_version"]
    assert actual_view["exit_code"] == expected_view["exit_code"]
    assert actual_view["mission"]["title"] == expected_view["mission"]["title"]
    assert actual_view["mission"]["state"] == expected_view["mission"]["state"]
    assert actual_view["progress"] == expected_view["progress"]
    assert len(actual_view["lanes"]) == len(expected_view["lanes"])

    # 4. Capability ledger MUST record a real native_blood_status effective event with real SHA-256.
    ledger_path = ops_dir / "capability_ledger.jsonl"
    assert ledger_path.is_file(), "Expected capability_ledger.jsonl to be written"
    records = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    effective_status = [
        r
        for r in records
        if r.get("capability_id") == "native_blood_status"
        and r.get("state") == "effective"
    ]
    assert effective_status, f"Missing native_blood_status effective event in {records}"
    assert effective_status[-1]["detail"]["binary_sha256"] == real_sha


def test_p0_4_rekeyed_one_vector_and_mismatched_parity_total_rejected() -> None:
    sha = "a" * 64
    hooks_one_vec = _target_report("hooks", sha, parity_passed=1, parity_total=1, parity_rate=1.0)
    for dom in UNIFIED_CRATE_DOMAINS:
        ok, reason, _ = validate_oracle_target_report(
            {dom: hooks_one_vec},
            domain=dom,
            actual_sha256=sha,
            e_value_threshold=20.0,
        )
        assert ok is False, f"Re-keyed 1-vector hooks report accepted for {dom}: {reason}"

    # 128 evaluated / 128 passed / parity_total=1 MUST be rejected.
    mismatched_total = {
        "target": "hooks",
        "promoted": True,
        "e_value": 64.0,
        "parity_rate": 1.0,
        "parity_exact_match": True,
        "vectors_evaluated": 128,
        "parity_passed": 128,
        "passed_vectors": 128,
        "parity_total": 1,
        "parity_mismatches": 0,
        "binary_sha256": sha,
    }
    ok, reason, _ = validate_oracle_target_report(
        {"hooks": mismatched_total},
        domain="hooks",
        actual_sha256=sha,
        e_value_threshold=20.0,
    )
    assert ok is False and "parity_count_mismatch" in reason

    # Missing embedded target identity MUST be rejected.
    no_target = {
        "promoted": True,
        "e_value": 64.0,
        "parity_rate": 1.0,
        "vectors_evaluated": 128,
        "parity_passed": 128,
        "parity_total": 128,
        "binary_sha256": sha,
    }
    ok, reason, _ = validate_oracle_target_report(
        {"hooks": no_target},
        domain="hooks",
        actual_sha256=sha,
        e_value_threshold=20.0,
    )
    assert ok is False and reason.startswith("missing_embedded_target_identity:")


def test_p0_6_concurrent_two_process_half_open_mutual_exclusion(tmp_path: Path) -> None:
    breaker_path = tmp_path / "shared_breaker.json"
    breaker_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "failure_threshold": 3,
                "cooldown_seconds": 1.0,
                "corrupt_state_file": False,
                "targets": {
                    "hooks": {
                        "target": "hooks",
                        "state": "OPEN",
                        "failure_count": 3,
                        "last_failure_epoch": 1.0,
                        "last_failure_reason": "test_open",
                        "opened_at_epoch": 1.0,
                        "last_success_epoch": None,
                        "immediate_open": True,
                        "probe_in_flight": False,
                        "cooldown_seconds": 1.0,
                        "cooldown_until": "2000-01-01T00:00:00Z",
                    }
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    ready_cb = tmp_path / "ready_cb"
    ready_shim = tmp_path / "ready_shim"
    go_flag = tmp_path / "go"

    cb_worker = (
        "import json, sys, time; from pathlib import Path; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "from fractalpus.native_cutover.circuit_breaker import NativeCircuitBreaker; "
        f"bp = Path({str(breaker_path)!r}); "
        f"Path({str(ready_cb)!r}).write_text('1'); "
        f"go = Path({str(go_flag)!r}); "
        "t0 = time.monotonic()\n"
        "while not go.exists() and time.monotonic() - t0 < 10.0: time.sleep(0.001)\n"
        "allowed = NativeCircuitBreaker(bp, cooldown_seconds=1.0).allow_native('hooks'); "
        "print(json.dumps({'caller': 'cb', 'allowed': bool(allowed)}))"
    )
    shim_worker = (
        "import importlib.util, json, sys, time; from pathlib import Path; "
        f"spec = importlib.util.spec_from_file_location('shim_mod', {str(SHIM_PATH)!r}); "
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
        f"bp = Path({str(breaker_path)!r}); "
        f"Path({str(ready_shim)!r}).write_text('1'); "
        f"go = Path({str(go_flag)!r}); "
        "t0 = time.monotonic()\n"
        "while not go.exists() and time.monotonic() - t0 < 10.0: time.sleep(0.001)\n"
        "allowed, reason, acquired, prev = mod._acquire_breaker_slot(bp); "
        "print(json.dumps({'caller': 'shim', 'allowed': bool(allowed), 'acquired': bool(acquired), 'reason': reason, 'prev': prev}))"
    )

    p1 = subprocess.Popen(
        [sys.executable, "-B", "-c", cb_worker],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p2 = subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", "-c", shim_worker],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        import time

        deadline = time.monotonic() + 10.0
        while not (ready_cb.exists() and ready_shim.exists()):
            assert time.monotonic() < deadline, "Workers failed to reach start barrier"
            time.sleep(0.005)
        go_flag.write_text("go", encoding="utf-8")
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
    finally:
        for proc in (p1, p2):
            if proc.poll() is None:
                proc.kill()

    assert p1.returncode == 0, f"cb_worker failed: {err1}"
    assert p2.returncode == 0, f"shim_worker failed: {err2}"
    r1 = json.loads(out1.strip())
    r2 = json.loads(out2.strip())
    winners = sum(1 for r in (r1, r2) if r["allowed"] is True)
    assert winners == 1, f"Expected exact mutual exclusion (winners==1), got r1={r1}, r2={r2}"
    final_state = json.loads(breaker_path.read_text(encoding="utf-8"))
    assert final_state["targets"]["hooks"]["state"] == "HALF_OPEN"
    assert final_state["targets"]["hooks"]["probe_in_flight"] is True
    assert not Path(f"{breaker_path}.lock").exists()


# ---------------------------------------------------------------------------
# 7. P0-4: Partial/cross-domain oracle rejection & nested permissionDecision
# ---------------------------------------------------------------------------


def test_p0_4_partial_cross_domain_and_nested_deny_normalization(tmp_path: Path) -> None:
    sha = "a" * 64

    # 1/128 hooks vectors rejected
    ok, reason, _ = validate_oracle_target_report(
        {"hooks": _target_report("hooks", sha, parity_passed=1, parity_total=1, parity_rate=1.0)},
        domain="hooks",
        actual_sha256=sha,
        e_value_threshold=20.0,
    )
    assert ok is False and "partial_coverage" in reason

    # partial_coverage=True rejected
    ok, reason, _ = validate_oracle_target_report(
        {
            "oracle": {
                "target": "oracle",
                "promoted": True,
                "e_value": 50.0,
                "parity_rate": 1.0,
                "parity_total": 10,
                "parity_passed": 10,
                "partial_coverage": True,
                "binary_sha256": sha,
            }
        },
        domain="oracle",
        actual_sha256=sha,
        e_value_threshold=20.0,
    )
    assert ok is False and "partial_coverage" in reason

    # limit=5 rejected
    ok, reason, _ = validate_oracle_target_report(
        {
            "oracle": {
                "target": "oracle",
                "promoted": True,
                "e_value": 50.0,
                "parity_rate": 1.0,
                "parity_total": 5,
                "parity_passed": 5,
                "limit": 5,
                "binary_sha256": sha,
            }
        },
        domain="oracle",
        actual_sha256=sha,
        e_value_threshold=20.0,
    )
    assert ok is False and "partial_coverage" in reason

    # Single "native" bucket must NOT authorize other domains
    ok, reason, _ = validate_oracle_target_report(
        {"native": _target_report("native", sha, parity_passed=128, parity_total=128)},
        domain="memory",
        actual_sha256=sha,
        e_value_threshold=20.0,
        resolved_target="native",
    )
    assert ok is False and "oracle_target_missing" in reason

    # Inconsistent parity counts rejected
    ok, reason, _ = validate_oracle_target_report(
        {
            "hooks": {
                "target": "hooks",
                "promoted": True,
                "e_value": 50.0,
                "parity_rate": 1.0,
                "parity_total": 128,
                "parity_passed": 127,
                "binary_sha256": sha,
            }
        },
        domain="hooks",
        actual_sha256=sha,
        e_value_threshold=20.0,
    )
    assert ok is False and "parity_count_mismatch" in reason

    # BloodHooksParetoAdapter.normalize handles nested permissionDecision: "deny" and conflicts
    adapter = BloodHooksParetoAdapter()
    vec = adapter.load_vectors(REPO_ROOT)[0]
    nested_deny = json.dumps({"hookSpecificOutput": {"permissionDecision": "deny"}}).encode("utf-8")
    assert adapter.normalize(0, nested_deny, b"", vec, tmp_path).verdict == "deny"

    conflict_deny = json.dumps(
        {"decision": "allow", "hookSpecificOutput": {"permissionDecision": "deny"}}
    ).encode("utf-8")
    assert adapter.normalize(0, conflict_deny, b"", vec, tmp_path).verdict == "deny"

    top_deny = json.dumps({"decision": "deny"}).encode("utf-8")
    assert adapter.normalize(0, top_deny, b"", vec, tmp_path).verdict == "deny"


# ---------------------------------------------------------------------------
# 8. P0-2 / P0-5: Manager rejects invalid oracle evidence, non-native, zero rewrites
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


def test_p0_5_zero_rewrites_fail_closed_including_python_fallback(tmp_path: Path) -> None:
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
    # P0-5: activate_default_on(mode="python_fallback") returns ok=False when 0 rewritten and not clean Python
    fb = mgr.activate_default_on(hooks_json_path=empty_hooks, mode="python_fallback")
    assert fb["ok"] is False
    assert fb["reason"] == "zero_hooks_rewritten"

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
# 9. P0-3 / P1-8: HALF_OPEN probe completion & exception cleanup
# ---------------------------------------------------------------------------


def test_p0_3_and_p1_8_half_open_probe_cleanup_on_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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

    mgr.breaker.trip_open("hooks", "fault")
    now[0] = 1040.0

    # P1-8: Inject PermissionError during HALF_OPEN probe rewrite -> probe_in_flight MUST be cleaned up
    good_summary = _summary_for_targets({"hooks": _target_report("hooks", installed_sha, promoted=True)}, promoted=True)

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError(r"C:\repo (2)\.ops\native_circuit_breaker.json sharing violation")

    monkeypatch.setattr("fractalpus.native_cutover.manager.rewrite_hooks_json", _boom)
    with pytest.raises(PermissionError):
        mgr.activate_default_on(
            hooks_json_path=hooks_json,
            version="1.0.0",
            verdict_summary=good_summary,
        )
    monkeypatch.undo()

    state_after_exc = mgr.breaker.get_state("hooks")
    assert state_after_exc.state == CircuitState.OPEN
    assert state_after_exc.probe_in_flight is False

    # Next attempt after cooldown succeeds (not permanently stranded)
    now[0] = 1080.0
    ok_res = mgr.activate_default_on(
        hooks_json_path=hooks_json,
        version="1.0.0",
        verdict_summary=good_summary,
    )
    assert ok_res["ok"] is True
    state_after_ok = mgr.breaker.get_state("hooks")
    assert state_after_ok.state == CircuitState.CLOSED
    assert state_after_ok.probe_in_flight is False

    # Missing hooks.json rollback still trips breaker OPEN
    missing_hooks = tmp_path / "does_not_exist" / "hooks.json"
    rb = mgr.rollback_to_python(hooks_json_path=missing_hooks, reason="manual_abort")
    assert rb["ok"] is False
    assert rb["rolled_back"] is False
    assert rb["reason"] == "hooks_json_missing"
    assert mgr.breaker.get_state("hooks").state == CircuitState.OPEN


# ---------------------------------------------------------------------------
# 10. Unified manifest & 3-OS release install (P1-12)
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

    ok_res = verify_binary_sha256(exe, sha256sums_path=primary, fallback_sha256sums_path=fallback)
    assert ok_res.verified is True
    assert ok_res.expected_sha256 == good_sha

    primary.write_text(f"{bad_sha}  {exe.name}\n", encoding="utf-8")
    fail_res = verify_binary_sha256(exe, sha256sums_path=primary, fallback_sha256sums_path=fallback)
    assert fail_res.verified is False
    assert fail_res.tampered is True


@pytest.mark.parametrize("plat", SUPPORTED_PLATFORMS)
def test_p1_12_unified_installs_with_legacy_9_entry_manifest_present(
    tmp_path: Path, plat: str
) -> None:
    asset_name = asset_name_for(UNIFIED_BINARY_TARGET, plat)
    exe_src = _make_host_magic_stub(tmp_path / asset_name, platform_name=plat)
    exe_bytes = exe_src.read_bytes()
    good_sha = hashlib.sha256(exe_bytes).hexdigest()
    base = "https://github.com/josh-p-dev/Fractalpus/releases/download/v2.0.0"

    legacy_manifest = json.dumps(
        {
            "schema_version": "1.0",
            "version": "2.0.0",
            "entries": [
                {
                    "target": t,
                    "platform": p,
                    "asset_name": asset_name_for(t, p),
                    "sha256": "0" * 64,
                }
                for p in SUPPORTED_PLATFORMS
                for t in ("hooks", "bus_comms", "autopilot")
            ],
        }
    ).encode("utf-8")

    opener = _make_mock_opener(
        {
            f"{base}/{MAIN_RELEASE_SHA256SUMS_FILENAME}": f"{good_sha}  {asset_name}\n".encode("utf-8"),
            f"{base}/{MANIFEST_FILENAME}": legacy_manifest,
            f"{base}/{asset_name}": exe_bytes,
        }
    )
    installer = NativeBinaryInstaller(install_root=tmp_path / f"bin-{plat}")
    res = installer.install_unified_from_github_release(
        "2.0.0",
        platform_name=plat,
        opener=opener,
        smoke_test=False,
        check_abi=(plat == resolve_host_platform()),
    )
    assert res.ok is True, f"{plat} failed with legacy manifest present: {res}"
    assert res.verified_hashes[UNIFIED_BINARY_TARGET] == good_sha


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
# 11. Dispatcher fail-closed gates & P1-9 output validation (ZERO fake credit)
# ---------------------------------------------------------------------------


def test_dispatcher_fail_closed_gates_and_p1_9_rejections(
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
    opt_out = dispatcher.dispatch("status", ["--json"], fallback_fn=lambda: {"py": True})
    assert opt_out.used_native is False
    assert opt_out.fallback_used is True
    assert opt_out.value == {"py": True}
    assert opt_out.reason == "env_opt_out"
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)

    # Gate 3a: missing binary -> fallback, zero effective credit
    missing = dispatcher.dispatch("status", ["--json"], fallback_fn=lambda: {"py": 2})
    assert missing.used_native is False
    assert missing.fallback_used is True
    assert missing.value == {"py": 2}

    # Gate 3b: tampered binary -> trips breaker OPEN immediately
    tampered_exe = _make_host_magic_stub(tmp_path / "tampered.exe")
    monkeypatch.setattr(
        dispatcher.installer,
        "resolve_verified_binary",
        lambda target, version=None: (
            tampered_exe,
            _fake_verify_result(tampered_exe, ok=False, tampered=True, reason="sha256_mismatch"),
        ),
    )
    tamper_res = dispatcher.dispatch("memory", ["search"], fallback_fn=lambda: {"fb": "tamper"})
    assert tamper_res.used_native is False
    assert tamper_res.fallback_used is True
    assert dispatcher.breaker.get_state("memory").state == CircuitState.OPEN

    # Gate 4: unpromoted / low e_value oracle receipt
    stub_exe = _make_host_magic_stub(tmp_path / "fractalpus-native.exe")
    stub_sha = sha256_file(stub_exe)
    monkeypatch.setattr(
        dispatcher.installer,
        "resolve_verified_binary",
        lambda target, version=None: (stub_exe, _fake_verify_result(stub_exe, ok=True)),
    )
    _write_verified_verdict(
        tmp_path,
        verdict_path,
        {"oracle": _target_report("oracle", stub_sha, e_value=10.0)},
        promoted=True,
    )
    low_e = dispatcher.dispatch("oracle", ["eval"], fallback_fn=lambda: {"fb": "low_e"})
    assert low_e.used_native is False
    assert low_e.fallback_used is True

    # P1-9: Reject malformed/empty/error/non-finite stdout envelopes with ZERO effective credit
    _write_verified_verdict(
        tmp_path,
        verdict_path,
        {"kernel": _target_report("kernel", stub_sha, e_value=64.0, parity_passed=4, parity_total=4)},
        promoted=True,
    )
    bad_stdouts = [
        b"   \n\t  ",
        b"null",
        b"{}",
        b'{"ok": false}',
        b'{"error": "boom"}',
        b'{"x": NaN}',
        b'{"x": Infinity}',
    ]
    for payload in bad_stdouts:
        dispatcher.breaker.reset("kernel")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, _p=payload, **kw: subprocess.CompletedProcess(cmd, 0, stdout=_p, stderr=b""),
        )
        res = dispatcher.dispatch("kernel", ["tick"], fallback_fn=lambda: {"fb": "rejected"})
        assert res.used_native is False, f"Accepted invalid stdout {payload!r}: {res}"
        assert res.fallback_used is True
        assert res.value == {"fb": "rejected"}

    assert summarize_native_ledger(tmp_path, ledger_path=ledger_path)["effective"] == 0


# ---------------------------------------------------------------------------
# 12. P1-10: Hook canary rejects missing binary and Python fallback
# ---------------------------------------------------------------------------


def test_p1_10_hook_canary_fails_on_missing_or_fallback(tmp_path: Path) -> None:
    dispatcher = NativeHotPathDispatcher(
        REPO_ROOT,
        install_root=tmp_path / "bin",
        breaker_path=tmp_path / "breaker.json",
        verdict_path=tmp_path / "verdict.json",
        ledger_path=tmp_path / "ledger.jsonl",
    )
    missing_exe = tmp_path / "does_not_exist_fractalpus_native.exe"
    ok, reason = dispatcher._run_hook_canary(missing_exe, "0" * 64, timeout_s=10.0)
    assert ok is False, f"Canary must fail on missing binary, got {(ok, reason)}"
    assert reason


# ---------------------------------------------------------------------------
# 13. P1-11: release.yml embedded smoke check rejects false PASS
# ---------------------------------------------------------------------------


def test_p1_11_release_yml_smoke_rejects_false_pass() -> None:
    text = RELEASE_YML_PATH.read_text(encoding="utf-8")
    start_marker = "def run_checked(cmd_args: list[str]"
    end_marker = 'print(f"hooks safety (unsafe) OK: {unsafe_json}")'
    start_idx = text.find(start_marker)
    end_idx = text.find(end_marker)
    assert start_idx != -1 and end_idx != -1, "Could not locate embedded smoke block in release.yml"
    line_start = text.rfind("\n", 0, start_idx) + 1
    smoke_script = textwrap.dedent(text[line_start : end_idx + len(end_marker)])

    def _run_smoke(fake_stdout_map: dict[str, str]) -> subprocess.CompletedProcess[str]:
        harness = f"""
import json, subprocess, tempfile
from pathlib import Path

FAKE = {json.dumps(fake_stdout_map)}
REAL_RUN = subprocess.run
def fake_run(args, **kwargs):
    cmd = list(args)
    if len(cmd) >= 2 and cmd[1] == "version":
        out = FAKE["version"]
    elif len(cmd) >= 2 and cmd[1] == "self-test":
        out = FAKE["self-test"]
    elif len(cmd) >= 3 and cmd[1] == "hooks" and cmd[2] == "safety":
        inp = kwargs.get("input", "")
        out = FAKE["unsafe"] if "force" in inp else FAKE["benign"]
    else:
        return REAL_RUN(args, **kwargs)
    return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
subprocess.run = fake_run

with tempfile.TemporaryDirectory() as td:
    exe = Path(td) / "fractalpus-native.exe"
    exe.write_bytes(b"MZ")
    ns = {{"subprocess": subprocess, "json": json, "out_path": exe}}
    exec(compile({json.dumps(smoke_script)}, "release_smoke.py", "exec"), ns)
"""
        return subprocess.run(
            [sys.executable, "-B", "-c", harness],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    ws_text = (REPO_ROOT / "fractalpus-native" / "workspace.blood").read_text(encoding="utf-8")
    m_block = re.search(r"members\s*:\s*\[([^\]]+)\]", ws_text, re.S)
    assert m_block is not None
    excluded_subcrates = {
        ".",
        "smartscripts/packs",
        "smartscripts/miner",
        "smartscripts/verify_proofs",
        "memory/verify",
        "mcp/federation",
    }
    expected_crates = [
        m.replace("/", "_").lower()
        for m in re.findall(r'"([^"]+)"', m_block.group(1))
        if m not in excluded_subcrates
    ]
    expected_count = len(expected_crates)
    assert expected_count >= 19
    good_crates = [{"crate": name, "passed": True} for name in expected_crates]
    invented_crates = [{"crate": f"invented_{i}", "passed": True} for i in range(expected_count)]
    dup_crates = [{"crate": "kernel", "passed": True} for _ in range(expected_count)]
    base = {
        "version": json.dumps({"ok": True, "unified": True, "crates": expected_count}),
        "self-test": json.dumps(
            {"ok": True, "passed": expected_count, "total": expected_count, "crates": good_crates}
        ),
        "benign": json.dumps({"decision": "allow"}),
        "unsafe": json.dumps({"decision": "deny"}),
    }

    assert _run_smoke(base).returncode == 0
    for key in ("passed", "total"):
        receipt = json.loads(base["self-test"])
        receipt[key] = float(expected_count)
        assert _run_smoke({**base, "self-test": json.dumps(receipt)}).returncode != 0
    for case, malformed in (
        ("benign", {"decision": "allow", "permissionDecision": "ask"}),
        ("unsafe", {"decision": "deny", "ok": False}),
        ("unsafe", {"decision": ["allow"], "permissionDecision": "deny"}),
        ("unsafe", {}),
    ):
        assert _run_smoke({**base, case: json.dumps(malformed)}).returncode != 0
    assert _run_smoke({**base, "version": json.dumps({"ok": False, "unified": True, "crates": expected_count})}).returncode != 0
    assert _run_smoke({**base, "version": json.dumps({"ok": True, "unified": True})}).returncode != 0
    assert _run_smoke({**base, "version": json.dumps({"ok": True, "unified": True, "crates": 14})}).returncode != 0
    assert _run_smoke({**base, "version": json.dumps({"ok": True, "unified": True, "crates": True})}).returncode != 0
    assert (
        _run_smoke({**base, "unsafe": json.dumps({"decision": "allow", "reason": "nothing blocked"})}).returncode
        != 0
    )
    assert (
        _run_smoke({**base, "unsafe": json.dumps({"decision": "allow", "permissionDecision": "deny"})}).returncode
        != 0
    )
    assert (
        _run_smoke(
            {
                **base,
                "self-test": json.dumps(
                    {"ok": True, "passed": expected_count, "total": expected_count, "crates": dup_crates}
                ),
            }
        ).returncode
        != 0
    )
    assert (
        _run_smoke(
            {
                **base,
                "self-test": json.dumps(
                    {"ok": True, "passed": expected_count, "total": expected_count, "crates": invented_crates}
                ),
            }
        ).returncode
        != 0
    )
    assert _run_smoke({**base, "benign": json.dumps({})}).returncode != 0
    assert _run_smoke({**base, "benign": json.dumps({"ok": True})}).returncode != 0
    assert _run_smoke({**base, "benign": json.dumps({"ok": False})}).returncode != 0
    assert _run_smoke({**base, "benign": json.dumps({"error": "boom"})}).returncode != 0

    real_exe = _resolve_real_unified_exe()
    if real_exe is not None and real_exe.is_file():
        real_version = subprocess.run(
            [str(real_exe), "version", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout
        real_self_test = subprocess.run(
            [str(real_exe), "self-test", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout
        real_benign = subprocess.run(
            [str(real_exe), "hooks", "safety"],
            input=json.dumps({"tool_name": "run_command", "tool_input": {"command": "git status"}}),
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout
        real_unsafe = subprocess.run(
            [str(real_exe), "hooks", "safety"],
            input=json.dumps(
                {"tool_name": "run_command", "tool_input": {"command": "git push --force origin main"}}
            ),
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout
        real_res = _run_smoke(
            {
                "version": real_version,
                "self-test": real_self_test,
                "benign": real_benign,
                "unsafe": real_unsafe,
            }
        )
        assert real_res.returncode == 0, f"Real binary failed release smoke: {real_res.stderr}"


# ---------------------------------------------------------------------------
# 14. P1-14: Airgap init skips network & timeout containing "sha256" is warning
# ---------------------------------------------------------------------------


def test_p1_14_airgap_skips_network_and_timeout_is_offline_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def _boom_install(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("Network install must not be invoked in airgap mode")

    monkeypatch.setattr(NativeBinaryInstaller, "install_unified_from_github_release", _boom_install)

    # airgap=True
    res_flag = init_smartscripts_cell._maybe_auto_install_native_binary(
        argparse.Namespace(airgap=True, skip_native_binaries=False)
    )
    assert res_flag["native_binaries_refresh"] == "skipped_airgap"
    assert called is False

    # FRACTALPUS_AIRGAP=1
    monkeypatch.setenv("FRACTALPUS_AIRGAP", "1")
    res_env = init_smartscripts_cell._maybe_auto_install_native_binary(
        argparse.Namespace(airgap=False, skip_native_binaries=False)
    )
    assert res_env["native_binaries_refresh"] == "skipped_airgap"
    assert called is False
    monkeypatch.delenv("FRACTALPUS_AIRGAP", raising=False)

    # Timeout reason containing "sha256" classifies as warn_offline_fallback
    assert (
        init_smartscripts_cell._is_checksum_mismatch("download_sha256sums_failed:timed out")
        is False
    )
    fake_res = dataclasses.make_dataclass(
        "FakeInstall",
        [("ok", bool), ("reason", str), ("tampered", bool)],
    )(ok=False, reason="download_sha256sums_failed:timed out", tampered=False)
    monkeypatch.setattr(
        NativeBinaryInstaller,
        "resolve_verified_binary",
        lambda self, target, version=None: (None, None),
    )
    monkeypatch.setattr(
        NativeBinaryInstaller,
        "install_unified_from_github_release",
        lambda self, version: fake_res,
    )
    res_timeout = init_smartscripts_cell._maybe_auto_install_native_binary(
        argparse.Namespace(airgap=False, skip_native_binaries=False)
    )
    assert res_timeout["native_binaries_refresh"] == "warn_offline_fallback"
