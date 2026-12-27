"""Behavioral tests for Sovereign Yin-Yang Portal and v5.0.0 Parity Release Gate."""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from fractalpus.sovereign.yin_yang_portal import (
    GENESIS_SHA256,
    PORTAL_ORGANS,
    PORTAL_OUTCOMES,
    REDACTED_LOCAL_PATH_TOKEN,
    REDACTED_SECRET_TOKEN,
    SovereignPortalSession,
    decode_jsonrpc_frame,
    encode_jsonrpc_frame,
    evaluate_perturbation_gate,
    redact_egress_payload,
    strip_clock_entropy,
    verify_receipt_chain,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_perturbation_gate_three_outcomes() -> None:
    assert set(PORTAL_OUTCOMES) == {"act", "escalate", "hold"}
    assert "blood_s0" in PORTAL_ORGANS
    assert "jev_s1" in PORTAL_ORGANS
    assert "deepseek_s2" in PORTAL_ORGANS

    # Act
    assert evaluate_perturbation_gate(0.92, 0.05, 0.04, 0) == "act"
    assert evaluate_perturbation_gate(0.80, 0.15, 0.10, 0) == "act"

    # Escalate boundaries
    assert evaluate_perturbation_gate(0.79, 0.05, 0.05, 0) == "escalate"
    assert evaluate_perturbation_gate(0.90, 0.16, 0.05, 0) == "escalate"
    assert evaluate_perturbation_gate(0.90, 0.05, 0.11, 0) == "escalate"
    assert evaluate_perturbation_gate(0.95, 0.01, 0.01, 1) == "escalate"

    # Hold boundaries
    assert evaluate_perturbation_gate(0.49, 0.01, 0.01, 0) == "hold"
    assert evaluate_perturbation_gate(0.95, 0.36, 0.01, 0) == "hold"
    assert evaluate_perturbation_gate(0.95, 0.01, 0.26, 0) == "hold"


def test_redact_egress_secrets_and_cross_platform_user_paths() -> None:
    s_openrouter = "sk-or-" + "v1-0123456789abcdef"
    s_openai = "sk-" + "proj1234567890abcdef"
    s_gh_classic = "ghp_" + "1234567890abcdef"
    s_gh_pat = "github_pat_" + "1234567890_abcdef"
    s_google = "AIza" + "SyA1234567890abcdef1234"
    s_slack = "xoxb-" + "1234567890-abcdef"
    s_aws = "AKIA" + "IOSFODNN7EXAMPLE"
    s_bearer = "eyJhbGciOiJIUzI1NiJ9" + ".payload.sig"
    s_pem_head = "-----BE" + "GIN RSA PRIVATE KEY-----"
    s_pem_tail = "-----EN" + "D RSA PRIVATE KEY-----"
    p_win_c = "C:\\Us" + "ers\\alice\\Documents\\secret.txt"
    p_win_d = "D:\\Us" + "ers\\bob\\workspace\\repo"
    p_mac = "/Us" + "ers/charlie/Projects/app"
    p_linux = "/ho" + "me/dana/.config/keys"

    sample = "\n".join(
        [
            f"openrouter={s_openrouter}",
            f"openai={s_openai}",
            f"gh_classic={s_gh_classic}",
            f"gh_pat={s_gh_pat}",
            f"google={s_google}",
            f"slack={s_slack}",
            f"aws={s_aws}",
            f"auth=Bearer {s_bearer}",
            f"{s_pem_head}\nMIIEowIBAAKCAQEA\n{s_pem_tail}",
            f"win_c={p_win_c}",
            f"win_d={p_win_d}",
            f"mac={p_mac}",
            f"linux={p_linux}",
        ]
    )
    res = redact_egress_payload(sample)
    assert res.secret_count >= 9
    assert res.local_path_count == 4
    assert res.total_redactions == res.secret_count + res.local_path_count

    for leaked in (
        s_openrouter,
        s_openai,
        s_gh_classic,
        s_gh_pat,
        s_google,
        s_slack,
        s_aws,
        s_bearer,
        "MIIEowIBAAKCAQEA",
        p_win_c,
        p_win_d,
        p_mac,
        p_linux,
    ):
        assert leaked not in res.redacted_text

    assert REDACTED_SECRET_TOKEN in res.redacted_text
    assert REDACTED_LOCAL_PATH_TOKEN in res.redacted_text


def test_strip_clock_entropy_recursive() -> None:
    payload = {
        "task": "triage",
        "timestamp_ns": 1700000000000,
        "nested": {
            "wall_clock_ms": 999999,
            "keep": "value",
            "items": [
                {"nonce": "n1", "ok": True},
                {"random_seed": 7, "ok": False},
            ],
        },
    }
    cleaned, stripped = strip_clock_entropy(payload)
    assert cleaned == {
        "task": "triage",
        "nested": {
            "keep": "value",
            "items": [{"ok": True}, {"ok": False}],
        },
    }
    assert set(stripped) == {
        "timestamp_ns",
        "nested.wall_clock_ms",
        "nested.items[0].nonce",
        "nested.items[1].random_seed",
    }


def test_jsonrpc_content_length_frame_roundtrip_and_errors() -> None:
    raw = encode_jsonrpc_frame(
        "sovereign.dispatch",
        {"organ": "jev_s1", "payload": {"score": 0.91}},
        frame_id=42,
    )
    assert raw.startswith(b"Content-Length: ")
    decoded = decode_jsonrpc_frame(raw)
    assert decoded == {
        "jsonrpc": "2.0",
        "id": 42,
        "method": "sovereign.dispatch",
        "params": {"organ": "jev_s1", "payload": {"score": 0.91}},
    }

    with pytest.raises(ValueError):
        decode_jsonrpc_frame(b"Content-Length: 999\r\n\r\n{}")
    with pytest.raises(ValueError):
        decode_jsonrpc_frame(b"not-a-frame")


def test_session_multi_organ_roundtrip_chain_and_tamper_detection() -> None:
    synth_dev_path = "C:\\Us" + "ers\\dev\\repo"
    session = SovereignPortalSession(
        handlers={
            "jev_s1": lambda req: {
                "route": "fast",
                "confidence": 0.93,
                "disagreement": 0.02,
                "perturbation_delta": 0.01,
                "timestamp_ns": 123,
            },
            "deepseek_s2": lambda req: {
                "plan": f"checked {synth_dev_path}",
                "confidence": 0.74,
                "disagreement": 0.10,
                "perturbation_delta": 0.05,
            },
        }
    )

    r1 = session.dispatch("jev_s1", {"prompt": "classify", "nonce": "abc"})
    r2 = session.dispatch("deepseek_s2", {"prompt": "plan"})

    assert r1.outcome == "act"
    assert r1.chain_verified is True
    assert "nonce" in r1.stripped_entropy_keys
    assert "timestamp_ns" in r1.stripped_entropy_keys

    assert r2.outcome == "escalate"
    assert r2.chain_verified is True
    assert synth_dev_path not in json.dumps(r2.sanitized_response)
    assert REDACTED_LOCAL_PATH_TOKEN in r2.sanitized_response["plan"]

    assert len(session.receipts) == len(r1.receipts) + len(r2.receipts)
    assert verify_receipt_chain(session.receipts, GENESIS_SHA256) is True

    # Tampering with any receipt breaks chain verification
    tampered = list(session.receipts)
    tampered[2] = replace(tampered[2], outcome="hold")
    assert verify_receipt_chain(tampered, GENESIS_SHA256) is False


def test_session_offline_degradation_hold_and_fail_open_escalate() -> None:
    session = SovereignPortalSession()

    res_hold = session.dispatch("auto_composer", {"workflow": "build"})
    assert res_hold.offline_degraded is True
    assert res_hold.outcome == "hold"
    assert res_hold.degradation_reason is not None
    assert res_hold.chain_verified is True

    res_esc = session.dispatch("mojo_kernel", {"kernel": "matmul"}, fail_open=True)
    assert res_esc.offline_degraded is True
    assert res_esc.outcome == "escalate"
    assert res_esc.chain_verified is True
    assert verify_receipt_chain(session.receipts) is True


def test_verify_v500_sovereign_parity_cli_json_subprocess() -> None:
    script = REPO_ROOT / "scripts" / "verify_v500_sovereign_parity.py"
    proc = subprocess.run(
        [sys.executable, "-B", str(script), "--json", "--repo-root", str(REPO_ROOT)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["version_target"] == "v5.0.0"

    checks = data["checks"]
    assert checks["workspace_blood_crates"]["passed"] is True
    assert checks["workspace_blood_crates"]["crate_count"] > 0

    hook_check = checks["hook_latency_and_bucket_a"]
    assert hook_check["passed"] is True
    assert hook_check["bucket_a_denied"] == 5
    assert hook_check["bucket_a_total"] == 5
    if hook_check["mode"] == "live_native":
        assert hook_check["p95_latency_ms"] < hook_check["p95_threshold_ms"]

    portal_check = checks["yin_yang_portal_roundtrip"]
    assert portal_check["passed"] is True
    assert set(portal_check["outcomes_observed"]) == {"act", "escalate", "hold"}
    assert portal_check["chain_verified"] is True
    assert portal_check["zero_secret_and_path_leakage"] is True

    installer_check = checks["installer_dry_run_parity"]
    assert installer_check["passed"] is True
    assert installer_check["dry_run"]["ok"] is True


def test_installer_dry_run_against_temp_file_fixture(tmp_path: Path) -> None:
    fixture_dir = tmp_path / "release"
    fixture_dir.mkdir(parents=True, exist_ok=True)
    install_dir = tmp_path / "bin"
    plugin_dir = tmp_path / "plugin"

    sys_name = platform.system().lower()
    if sys_name == "windows":
        asset_name = "fractalpus-native-windows-x86_64.exe"
    elif sys_name == "darwin":
        asset_name = "fractalpus-native-macos-arm64"
    else:
        asset_name = "fractalpus-native-linux-x86_64"

    payload = b"fixture-binary-bytes-v500\n"
    (fixture_dir / asset_name).write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    (fixture_dir / "SHA256SUMS.txt").write_text(f"{sha}  {asset_name}\n", encoding="utf-8")

    base_url = fixture_dir.as_uri()
    if os.name == "nt":
        pwsh = shutil.which("powershell") or shutil.which("pwsh") or "powershell"
        cmd = [
            pwsh,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(REPO_ROOT / "install.ps1"),
            "-DryRun",
            "-BaseUrl",
            base_url,
            "-InstallDir",
            str(install_dir),
            "-PluginDir",
            str(plugin_dir),
            "-SkipPathUpdate",
        ]
    else:
        cmd = [
            "bash",
            str(REPO_ROOT / "install.sh"),
            "--dry-run",
            "--base-url",
            base_url,
            "--install-dir",
            str(install_dir),
            "--plugin-dir",
            str(plugin_dir),
            "--skip-path-update",
        ]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert asset_name in proc.stdout
    assert "SHA256SUMS.txt" in proc.stdout or "Sums manifest:" in proc.stdout
    assert not install_dir.exists()


def test_perturbation_gate_invalid_nan_inf_and_missing_scores_fail_closed() -> None:
    # Direct gate checks for None, bool, non-numeric, NaN, Inf, out-of-range
    assert evaluate_perturbation_gate(None, 0.0, 0.0) == "hold"
    assert evaluate_perturbation_gate(0.95, None, 0.0) == "hold"
    assert evaluate_perturbation_gate(0.95, 0.0, None) == "hold"
    assert evaluate_perturbation_gate(True, 0.0, 0.0) == "hold"  # type: ignore[arg-type]
    assert evaluate_perturbation_gate("0.95", 0.0, 0.0) == "hold"  # type: ignore[arg-type]
    assert evaluate_perturbation_gate(math.nan, 0.0, 0.0) == "hold"
    assert evaluate_perturbation_gate(0.95, math.inf, 0.0) == "hold"
    assert evaluate_perturbation_gate(0.95, 0.0, -math.inf) == "hold"
    assert evaluate_perturbation_gate(1.01, 0.0, 0.0) == "hold"
    assert evaluate_perturbation_gate(-0.01, 0.0, 0.0) == "hold"

    # Session dispatch with {}, {"status": "error"}, and NaN/Inf scores must fail closed to "hold"
    session = SovereignPortalSession(
        handlers={
            "jev_s1": lambda _req: {},
            "deepseek_s2": lambda _req: {"status": "error"},
            "ephemeral_mind": lambda _req: {
                "confidence": math.nan,
                "disagreement": 0.0,
                "perturbation_delta": 0.0,
            },
            "auto_composer": lambda _req: {
                "confidence": 0.99,
                "disagreement": math.inf,
                "perturbation_delta": 0.0,
            },
        }
    )

    assert session.dispatch("jev_s1", {"task": "empty"}).outcome == "hold"
    assert session.dispatch("deepseek_s2", {"task": "error"}).outcome == "hold"
    assert session.dispatch("ephemeral_mind", {"task": "nan"}).outcome == "hold"
    assert session.dispatch("auto_composer", {"task": "inf"}).outcome == "hold"
    assert verify_receipt_chain(session.receipts) is True


def test_clock_entropy_firewall_deterministic_replay_receipt_hashes() -> None:
    def _run_with_ts(ts_ns: int) -> tuple[str, str]:
        session = SovereignPortalSession(
            handlers={
                "jev_s1": lambda _req: {
                    "verdict": "approved",
                    "confidence": 0.95,
                    "disagreement": 0.02,
                    "perturbation_delta": 0.01,
                    "timestamp_ns": ts_ns,
                }
            }
        )
        res = session.dispatch(
            "jev_s1",
            {"task": "replay_check", "timestamp_ns": ts_ns},
        )
        assert res.outcome == "act"
        assert len(res.receipts) == 3
        return res.receipts[1].receipt_sha256, res.receipts[2].receipt_sha256

    dispatch_sha_1, final_sha_1 = _run_with_ts(1700000000000000001)
    dispatch_sha_2, final_sha_2 = _run_with_ts(1999999999999999999)
    assert dispatch_sha_1 == dispatch_sha_2
    assert final_sha_1 == final_sha_2


def test_cross_runtime_secret_redaction_sk_live12345_forces_escalate() -> None:
    session = SovereignPortalSession(
        handlers={
            "jev_s1": lambda req: {
                "echo": req.get("msg"),
                "confidence": 0.99,
                "disagreement": 0.0,
                "perturbation_delta": 0.0,
            }
        }
    )
    fixture_secret = "sk-" + "live12345"
    res = session.dispatch("jev_s1", {"msg": f"hello {fixture_secret}"})
    assert res.secret_redacted_count == 1
    assert res.outcome == "escalate"
    assert fixture_secret not in json.dumps(res.to_dict())
    assert REDACTED_SECRET_TOKEN in res.sanitized_request["msg"]


def test_verify_v500_strict_release_fails_closed_without_native_or_blood() -> None:
    script = REPO_ROOT / "scripts" / "verify_v500_sovereign_parity.py"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(script),
            "--json",
            "--strict-release",
            "--repo-root",
            str(REPO_ROOT),
            "--blood-bin",
            str(REPO_ROOT / "__nonexistent_blood_bin__"),
            "--native-bin",
            str(REPO_ROOT / "__nonexistent_native_bin__"),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 1, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["release_ready"] is False
    assert data["strict_release"] is True


def test_specialist_liaison_redacts_egress_and_cli_entrypoint_smoke(tmp_path: Path) -> None:
    from fractalpus.cli import main as cli_main
    from fractalpus.sovereign.specialist_liaison import ManagerLiaison

    sample_file = tmp_path / "module.py"
    sample_file.write_text("def portal_probe() -> int:\n    return 1\n", encoding="utf-8")

    synth_secret = "sk-or-" + "v1-9876543210abcdef"
    synth_path = "C:\\Us" + "ers\\alice\\repo\\module.py"
    liaison = ManagerLiaison(tmp_path)
    capsule = liaison.investigate(
        f"Check portal_probe at {synth_path} with {synth_secret}",
        hints={"path": "module.py", "include_git_log": False},
    )
    assert synth_secret not in capsule.question
    assert synth_path not in capsule.question
    assert REDACTED_SECRET_TOKEN in capsule.question
    assert REDACTED_LOCAL_PATH_TOKEN in capsule.question
    assert any(c.startswith("module.py:") for c in capsule.citations)

    # Exercise live CLI entrypoint with a non-destructive help invocation
    assert cli_main(["--help"]) == 0


def test_check_hook_latency_and_bucket_a_uses_plural_hooks_for_unified_native(
    tmp_path: Path,
) -> None:
    import importlib.util

    script_path = REPO_ROOT / "scripts" / "verify_v500_sovereign_parity.py"
    spec = importlib.util.spec_from_file_location("_test_v500_parity_mod", script_path)
    assert spec is not None and spec.loader is not None
    parity_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(parity_mod)

    if os.name == "nt":
        wrapper = tmp_path / "fractalpus-native-test.cmd"
        wrapper.write_text(
            "@echo off\r\n"
            'if "%~1"=="hook" (\r\n'
            "  echo fractalpus-native: unknown command 'hook' 1>&2\r\n"
            "  exit /b 2\r\n"
            ")\r\n"
            'if "%~1"=="hooks" if "%~2"=="pre-tool-use" (\r\n'
            '  echo {"decision": "deny"}\r\n'
            "  exit /b 0\r\n"
            ")\r\n"
            "echo fractalpus-native: unknown command '%~1' 1>&2\r\n"
            "exit /b 2\r\n",
            encoding="utf-8",
        )
    else:
        wrapper = tmp_path / "fractalpus-native-test"
        wrapper.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "hook" ]; then\n'
            "  echo \"fractalpus-native: unknown command 'hook'\" >&2\n"
            "  exit 2\n"
            "fi\n"
            'if [ "$1" = "hooks" ] && [ "$2" = "pre-tool-use" ]; then\n'
            '  echo \'{"decision": "deny"}\'\n'
            "  exit 0\n"
            "fi\n"
            "echo \"fractalpus-native: unknown command '$1'\" >&2\n"
            "exit 2\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)

    # Confirm the wrapper itself rejects singular "hook"
    bad_proc = subprocess.run(
        [str(wrapper), "hook", "pre-tool-use"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert bad_proc.returncode == 2
    assert "unknown command 'hook'" in bad_proc.stderr

    result = parity_mod.check_hook_latency_and_bucket_a(
        REPO_ROOT, native_bin=str(wrapper)
    )
    assert result["mode"] == "live_native"
    assert result["bucket_a_denied"] == 5
    assert result["bucket_a_total"] == 5
    assert all(case["denied"] is True for case in result["cases"])
