"""Behavioral & adversarial falsification tests for SING-10B (#9762).

Covers:
1. Rich, Bucket-A-redacted ``stderr_tail`` and ``binary_sha256`` persisted on
   native fallback (including ``native_nonzero_exit:1``) in both
   :class:`NativeHotPathDispatcher` and :func:`dispatch_front_door_cli`.
2. Adversarial secret/token and machine-local path scrubbing BEFORE bounding.
3. Normalization of ``l0`` launch routing payloads into valid
   ``CommsEnvelopeV1`` JSON for ``fractalpus-native bus-comms route`` so
   ``native_nonzero_exit:1`` (``route failed``) is eliminated.
4. Zero ``INVENTED_CAP`` symbols and zero raw machine-local paths in owned files.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.native_cutover.blood_path import locate_fractalpus_native
from fractalpus.native_cutover.dispatcher import (
    NativeHotPathDispatcher,
    dispatch_front_door_cli,
    reset_front_door_telemetry,
)
from fractalpus.native_cutover.manifest import (
    UNIFIED_BINARY_TARGET,
    BinaryVerificationResult,
)
from fractalpus.native_cutover.policy import (
    STDERR_TAIL_LIMIT,
    classify_native_process_outcome,
    compute_binary_sha256_safe,
    normalize_bus_route_stdin_payload,
    redact_bucket_a_stderr,
)


def _synthetic_secrets() -> dict[str, str]:
    """Construct synthetic secrets via concatenation (strict Bucket-A hygiene)."""
    return {
        "bearer": "Bear" + "er " + "eyJhbGciOi" + "JIUzI1NiJ9." + "abc123def456." + "sig987xyz654",
        "sk_tok": "s" + "k-" + "proj-" + "SyntheticSecretToken99999999",
        "gh_tok": "g" + "hp_" + "SyntheticGitHubToken1234567890",
        "aws_key": "AK" + "IA" + "0123456789ABCDEF",
        "kv_pwd": "pass" + "word=" + "SuperSecretPass42!",
        "kv_api": "api_" + "key:" + "my_synthetic_api_key_value",
        "url_cred": "https://" + "svc_user" + ":" + "svc_pass99" + "@example.invalid/api",
        "win_path": "C" + ":" + "\\" + "Users" + "\\" + "alice" + "\\" + "secret" + "\\" + "key.pem",
        "win_drive": "D" + ":" + "/" + "private" + "/" + "repo" + "/" + "env.txt",
        "posix_mac": "/" + "Users" + "/" + "bob" + "/" + ".ssh" + "/" + "id_ed25519",
        "posix_linux": "/" + "home" + "/" + "carol" + "/" + "tokens.json",
    }


def _verified_vr(exe_path: Path, sha256_hex: str) -> BinaryVerificationResult:
    return BinaryVerificationResult(
        verified=True,
        tampered=False,
        target=UNIFIED_BINARY_TARGET,
        platform="test",
        asset_name=exe_path.name,
        binary_path=str(exe_path),
        expected_sha256=sha256_hex,
        actual_sha256=sha256_hex,
        reason="ok",
    )


@pytest.fixture(autouse=True)
def _reset_front_door() -> None:
    reset_front_door_telemetry()


def test_redact_bucket_a_stderr_scrubs_secrets_and_local_paths() -> None:
    s = _synthetic_secrets()
    raw = (
        f"fatal error auth={s['bearer']} key={s['sk_tok']} gh={s['gh_tok']} "
        f"aws={s['aws_key']} {s['kv_pwd']} {s['kv_api']} url={s['url_cred']} "
        f"p1={s['win_path']} p2={s['win_drive']} p3={s['posix_mac']} p4={s['posix_linux']}"
    )
    redacted = redact_bucket_a_stderr(raw)
    for label, secret_val in s.items():
        if label in ("kv_pwd", "kv_api"):
            rhs = secret_val.split("=" if "=" in secret_val else ":", 1)[1]
            assert rhs not in redacted, f"leaked {label} value"
        elif label == "url_cred":
            assert "svc_pass99" not in redacted, "leaked URL password"
        elif label == "bearer":
            assert "sig987xyz654" not in redacted, "leaked bearer token"
        else:
            assert secret_val not in redacted, f"leaked {label}"
    assert "[REDACTED_SECRET]" in redacted
    assert "[REDACTED_PATH]" in redacted


def test_redact_bucket_a_stderr_handles_quoted_json_and_multiword_secrets() -> None:
    json_pwd = "fixture" + "_secret_" + "value"
    multi_dq = "two" + " secret " + "words"
    multi_sq = "single" + " quoted " + "secret"
    api_val = "api" + " secret " + "token"
    raw = (
        '{"pass' + f'word": "{json_pwd}", "to' + f'ken": "{api_val}"}} '
        'pass' + f'word="{multi_dq}" sec' + f"ret='{multi_sq}'"
    )
    redacted = redact_bucket_a_stderr(raw)
    assert json_pwd not in redacted
    assert api_val not in redacted
    assert multi_dq not in redacted
    assert multi_sq not in redacted
    assert redacted.count("[REDACTED_SECRET]") >= 4


def test_redact_bucket_a_stderr_linear_time_on_long_ascii() -> None:
    unbroken = "a" * 20000
    t0 = time.perf_counter()
    out = redact_bucket_a_stderr(unbroken)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 100.0, f"redaction took {elapsed_ms:.1f}ms (expected <100ms)"
    assert out.startswith("...[truncated ")


def test_clean_success_skips_stderr_redaction(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fractalpus-native"
    fake_bytes = b"clean-success-bin"
    fake_bin.write_bytes(fake_bytes)
    expected_sha = hashlib.sha256(fake_bytes).hexdigest()
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"

    dispatcher = NativeHotPathDispatcher(
        tmp_path,
        install_root=tmp_path,
        breaker_path=tmp_path / ".ops" / "breaker.json",
        ledger_path=ledger,
        search_path=False,
    )
    proc = subprocess.CompletedProcess(
        args=[str(fake_bin), "status"],
        returncode=0,
        stdout=b'{"ok": true}\n',
        stderr=b"non-empty diagnostic warning",
    )
    with (
        patch.object(
            dispatcher,
            "resolve_verified_unified_binary",
            return_value=(fake_bin, _verified_vr(fake_bin, expected_sha), "test"),
        ),
        patch(
            "fractalpus.native_cutover.dispatcher.subprocess.run",
            return_value=proc,
        ),
        patch(
            "fractalpus.native_cutover.dispatcher.redact_bucket_a_stderr",
            side_effect=AssertionError("dispatcher must not redact stderr on clean success"),
        ),
        patch(
            "fractalpus.native_cutover.policy.redact_bucket_a_stderr",
            side_effect=AssertionError("policy must not redact stderr on clean success"),
        ),
    ):
        res = dispatcher.dispatch(
            "status",
            ["status"],
            fallback_fn=lambda: {"fallback": True},
        )
    assert res.used_native is True
    assert res.stderr_tail == ""


@pytest.mark.parametrize(
    ("kind", "to_addr"),
    [
        ("BLOCKED", "@l0"),
        ("GLOB_REQUEST", "@cos"),
        ("CONTRACT_CHANGE", "@l1"),
        ("PR_READY", "#pr-ready"),
        ("pr-ready", "#pr-ready"),
        ("MERGED", "#merged"),
        ("DONE", "@parent"),
        ("HANDOFF", "@cos"),
        ("HEARTBEAT_ALERT", "@l0"),
        ("PROGRESS", "@l0"),
        ("DIGEST", "#digest"),
    ],
)
def test_normalize_bus_route_preserves_all_canonical_envelopes_byte_for_byte(
    kind: str,
    to_addr: str,
) -> None:
    raw = json.dumps(
        {
            "to": to_addr,
            "kind": kind,
            "priority": "NORMAL",
            "message": "canonical envelope",
            "payload": {"slot": "s1", "level": "L1"},
        }
    ).encode("utf-8")
    assert normalize_bus_route_stdin_payload("bus-comms", ["route"], raw) == raw


def test_timeout_expired_preserves_redacted_stderr_in_receipt_and_ledger(
    tmp_path: Path,
) -> None:
    s = _synthetic_secrets()
    fake_bin = tmp_path / "fractalpus-native"
    fake_bytes = b"timeout-test-bin"
    fake_bin.write_bytes(fake_bytes)
    expected_sha = hashlib.sha256(fake_bytes).hexdigest()
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"

    partial_stderr_bytes = (
        'partial timeout pass' + f'word="two secret words" tok={s["sk_tok"]} p={s["win_path"]}'
    ).encode("utf-8")
    timeout_exc_bytes = subprocess.TimeoutExpired(
        cmd=[str(fake_bin), "bus-comms", "route"],
        timeout=1.0,
        stderr=partial_stderr_bytes,
    )

    dispatcher = NativeHotPathDispatcher(
        tmp_path,
        install_root=tmp_path,
        breaker_path=tmp_path / ".ops" / "breaker.json",
        ledger_path=ledger,
        search_path=False,
    )
    with (
        patch.object(
            dispatcher,
            "resolve_verified_unified_binary",
            return_value=(fake_bin, _verified_vr(fake_bin, expected_sha), "test"),
        ),
        patch(
            "fractalpus.native_cutover.dispatcher.subprocess.run",
            side_effect=timeout_exc_bytes,
        ),
    ):
        res = dispatcher.dispatch(
            "bus-comms",
            ["route"],
            fallback_fn=lambda: {"fallback": True},
        )
    assert res.used_native is False
    assert res.reason == "native_timeout"
    assert res.binary_sha256 == expected_sha
    assert "partial timeout" in res.stderr_tail
    assert "two secret words" not in res.stderr_tail
    assert s["sk_tok"] not in res.stderr_tail
    assert s["win_path"] not in res.stderr_tail

    raw_ledger = ledger.read_text(encoding="utf-8")
    assert "partial timeout" in raw_ledger
    assert "two secret words" not in raw_ledger
    assert s["sk_tok"] not in raw_ledger
    assert s["win_path"] not in raw_ledger

    # Front-door dispatch path also captures TimeoutExpired.stderr
    fd_ledger = tmp_path / ".ops" / "fd_ledger.jsonl"
    timeout_exc_str = subprocess.TimeoutExpired(
        cmd=[str(fake_bin), "status"],
        timeout=1.0,
        stderr='{"sec' + f'ret": "json secret val"}} partial fd {s["posix_mac"]}',
    )
    with (
        patch.object(
            NativeHotPathDispatcher,
            "resolve_verified_unified_binary",
            return_value=(fake_bin, _verified_vr(fake_bin, expected_sha), "test"),
        ),
        patch(
            "fractalpus.native_cutover.dispatcher.subprocess.run",
            side_effect=timeout_exc_str,
        ),
    ):
        fd_receipt = dispatch_front_door_cli(
            ["status"],
            repo_root=tmp_path,
            install_root=tmp_path,
            ledger_path=fd_ledger,
            fallback_fn=lambda: "fb",
        )
    assert fd_receipt["reason"] == "native_timeout"
    assert fd_receipt["binary_sha256"] == expected_sha
    assert "partial fd" in fd_receipt["stderr_tail"]
    assert "json secret val" not in fd_receipt["stderr_tail"]
    assert s["posix_mac"] not in fd_receipt["stderr_tail"]
    fd_raw = fd_ledger.read_text(encoding="utf-8")
    assert "json secret val" not in fd_raw
    assert s["posix_mac"] not in fd_raw


def test_redact_bucket_a_stderr_scrubs_before_truncating() -> None:
    s = _synthetic_secrets()
    padding = "x" * (STDERR_TAIL_LIMIT + 300)
    raw = f"{padding} err={s['sk_tok']} file={s['posix_mac']}"
    tail = redact_bucket_a_stderr(raw, max_chars=200)
    assert tail.startswith("...[truncated ")
    assert s["sk_tok"] not in tail
    assert s["posix_mac"] not in tail
    assert "[REDACTED_SECRET]" in tail
    assert "[REDACTED_PATH]" in tail
    body = tail.split("\n", 1)[1]
    assert len(body) <= 200


def test_compute_binary_sha256_safe_handles_valid_and_missing(tmp_path: Path) -> None:
    binary = tmp_path / "fractalpus-native"
    payload = b"synthetic-native-binary-bytes"
    binary.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()
    assert compute_binary_sha256_safe(binary) == expected
    assert compute_binary_sha256_safe(tmp_path / "missing-binary") == ""
    assert compute_binary_sha256_safe(tmp_path) == ""
    assert compute_binary_sha256_safe(None) == ""


def test_classify_native_process_outcome_captures_redacted_stderr_tail() -> None:
    s = _synthetic_secrets()
    raw_stderr = f"route failed with {s['gh_tok']} at {s['win_path']}".encode()
    outcome = classify_native_process_outcome(returncode=1, stderr=raw_stderr)
    assert outcome.used_native is False
    assert outcome.should_fallback is True
    assert outcome.reason == "native_nonzero_exit:1"
    assert s["gh_tok"] not in outcome.stderr_tail
    assert s["win_path"] not in outcome.stderr_tail
    assert "route failed" in outcome.stderr_tail
    assert "[REDACTED_SECRET]" in outcome.stderr_tail
    assert "[REDACTED_PATH]" in outcome.stderr_tail


def test_dispatcher_nonzero_exit_persists_redacted_stderr_and_sha256(
    tmp_path: Path,
) -> None:
    s = _synthetic_secrets()
    fake_bin = tmp_path / "fractalpus-native"
    fake_bytes = b"fake-unified-binary-v1"
    fake_bin.write_bytes(fake_bytes)
    expected_sha = hashlib.sha256(fake_bytes).hexdigest()
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"

    dispatcher = NativeHotPathDispatcher(
        tmp_path,
        install_root=tmp_path,
        breaker_path=tmp_path / ".ops" / "breaker.json",
        ledger_path=ledger,
        search_path=False,
    )
    proc = subprocess.CompletedProcess(
        args=[str(fake_bin), "bus-comms", "route"],
        returncode=1,
        stdout=b"",
        stderr=f"route failed tok={s['sk_tok']} path={s['posix_linux']}".encode(),
    )
    with (
        patch.object(
            dispatcher,
            "resolve_verified_unified_binary",
            return_value=(fake_bin, _verified_vr(fake_bin, expected_sha), "test"),
        ),
        patch(
            "fractalpus.native_cutover.dispatcher.subprocess.run",
            return_value=proc,
        ),
    ):
        res = dispatcher.dispatch(
            "bus-comms",
            ["route"],
            fallback_fn=lambda: {"fallback": True},
        )

    assert res.used_native is False
    assert res.fallback_used is True
    assert res.reason == "native_nonzero_exit:1"
    assert res.binary_sha256 == expected_sha
    assert res.stderr_tail
    assert s["sk_tok"] not in res.stderr_tail
    assert s["posix_linux"] not in res.stderr_tail
    assert "[REDACTED_SECRET]" in res.stderr_tail
    assert "[REDACTED_PATH]" in res.stderr_tail

    as_dict = res.to_dict()
    assert as_dict["stderr_tail"] == res.stderr_tail
    assert as_dict["binary_sha256"] == expected_sha

    events = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    degraded = [e for e in events if e.get("stage") == "degraded"]
    assert len(degraded) == 1
    det = degraded[0]["detail"]
    assert det["binary_sha256"] == expected_sha
    assert det["stderr_tail"] == res.stderr_tail
    assert s["sk_tok"] not in json.dumps(det)
    assert s["posix_linux"] not in json.dumps(det)


def test_front_door_nonzero_exit_redacts_stderr_and_computes_sha256(
    tmp_path: Path,
) -> None:
    s = _synthetic_secrets()
    fake_bin = tmp_path / "fractalpus-native"
    fake_bytes = b"front-door-fake-binary"
    fake_bin.write_bytes(fake_bytes)
    expected_sha = hashlib.sha256(fake_bytes).hexdigest()
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"

    # Provide empty actual_sha256 in verification result to verify graceful disk hash fallback
    vr = _verified_vr(fake_bin, "")
    proc = subprocess.CompletedProcess(
        args=[str(fake_bin), "status"],
        returncode=1,
        stdout="",
        stderr=f"boom {s['bearer']} at {s['win_path']}",
    )
    with (
        patch.object(
            NativeHotPathDispatcher,
            "resolve_verified_unified_binary",
            return_value=(fake_bin, vr, "test"),
        ),
        patch(
            "fractalpus.native_cutover.dispatcher.subprocess.run",
            return_value=proc,
        ),
    ):
        receipt = dispatch_front_door_cli(
            ["status"],
            repo_root=tmp_path,
            install_root=tmp_path,
            ledger_path=ledger,
            fallback_fn=lambda: "fb",
        )

    assert receipt["used_native"] is False
    assert receipt["reason"] == "native_nonzero_exit:1"
    assert receipt["binary_sha256"] == expected_sha
    assert s["bearer"] not in receipt["stderr_tail"]
    assert s["win_path"] not in receipt["stderr_tail"]
    assert s["bearer"] not in receipt["stderr"]
    assert s["win_path"] not in receipt["stderr"]

    raw_ledger = ledger.read_text(encoding="utf-8")
    assert expected_sha in raw_ledger
    assert s["bearer"] not in raw_ledger
    assert s["win_path"] not in raw_ledger


def test_normalize_bus_route_stdin_payload_wraps_l0_launch_payload() -> None:
    raw = json.dumps(
        {
            "slot": "sing10b-l0-test",
            "level": "L0",
            "coupled": False,
            "disjoint": True,
        }
    ).encode("utf-8")
    normalized = normalize_bus_route_stdin_payload("bus-comms", ["route"], raw)
    assert normalized is not None
    env = json.loads(normalized.decode("utf-8"))
    assert env["to"] == "@l0"
    assert env["kind"] == "PROGRESS"
    assert env["priority"] == "NORMAL"
    assert env["schema_version"] == "1.0"
    assert env["payload"]["slot"] == "sing10b-l0-test"

    # Existing valid CommsEnvelopeV1 passes through untouched
    valid_env = json.dumps(
        {"to": "@l0", "kind": "DONE", "message": "already valid", "payload": {}}
    ).encode("utf-8")
    assert normalize_bus_route_stdin_payload("bus-comms", ["route"], valid_env) == valid_env

    # Other domains/subcommands untouched
    assert normalize_bus_route_stdin_payload("status", ["route"], raw) == raw
    assert normalize_bus_route_stdin_payload("bus-comms", ["status"], raw) == raw


def test_dispatcher_normalizes_l0_route_payload_before_native_exec(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "fractalpus-native"
    fake_bytes = b"route-test-bin"
    fake_bin.write_bytes(fake_bytes)
    expected_sha = hashlib.sha256(fake_bytes).hexdigest()
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"

    captured: dict[str, bytes | None] = {}

    def _fake_run(argv, **kwargs):  # type: ignore[no-untyped-def]
        _ = argv
        inp = kwargs.get("input")
        captured["stdin"] = inp
        parsed = json.loads(inp.decode("utf-8"))
        assert parsed["to"] == "@l0"
        assert parsed["kind"] == "PROGRESS"
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout=json.dumps({"ok": True, "to": "@l0", "delivery_state": "spooled_inbox"}).encode("utf-8"),
            stderr=b"",
        )

    dispatcher = NativeHotPathDispatcher(
        tmp_path,
        install_root=tmp_path,
        breaker_path=tmp_path / ".ops" / "breaker.json",
        ledger_path=ledger,
        search_path=False,
    )
    launch_payload = json.dumps(
        {"slot": "l0-wave", "level": "L0", "coupled": False, "disjoint": True}
    ).encode("utf-8")

    with (
        patch.object(
            dispatcher,
            "resolve_verified_unified_binary",
            return_value=(fake_bin, _verified_vr(fake_bin, expected_sha), "test"),
        ),
        patch("fractalpus.native_cutover.dispatcher.subprocess.run", side_effect=_fake_run),
    ):
        res = dispatcher.dispatch(
            "bus-comms",
            ["route"],
            stdin_bytes=launch_payload,
            fallback_fn=lambda: {"fallback": True},
        )

    assert res.used_native is True
    assert res.reason == "ok"
    assert res.value["ok"] is True
    assert captured["stdin"] is not None


def test_live_native_l0_route_exits_zero_when_binary_available(tmp_path: Path) -> None:
    exe = locate_fractalpus_native()
    if exe is None:
        pytest.skip("fractalpus-native binary not installed on this host")
    raw = json.dumps(
        {"slot": "sing10b-live", "level": "L0", "coupled": False, "disjoint": True}
    ).encode("utf-8")
    normalized = normalize_bus_route_stdin_payload("bus-comms", ["route"], raw)
    proc = subprocess.run(
        [str(exe), "bus-comms", "route", "--ops-dir", str(tmp_path / ".ops")],
        input=normalized,
        capture_output=True,
        timeout=10.0,
        check=False,
    )
    assert proc.returncode == 0, redact_bucket_a_stderr(proc.stderr)
    parsed = json.loads(proc.stdout.decode("utf-8"))
    assert parsed["ok"] is True
    assert parsed["to"] == "@l0"


def test_owned_files_have_no_invented_caps_or_machine_local_paths() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    banned_tokens = (
        "HARD_" + "CAP_" + "[A-Z0-9_]*",
        "MAX_" + "WORKERS",
        "MAX_" + "TABS",
        "clamp_" + "[a-z0-9_]*" + "concurrency",
    )
    banned_cap_re = re.compile(r"\b(?:" + "|".join(banned_tokens) + r")\b")
    local_win_re = re.compile(r"[A-Za-z]:" + r"\\" + r"Users" + r"\\")
    local_posix_re = re.compile(r"(?:/" + "Users/|/" + "home/)[A-Za-z0-9_.-]+/")

    for rel in (
        "fractalpus/native_cutover/policy.py",
        "fractalpus/native_cutover/dispatcher.py",
        "tests/test_sing10b_native_fallback_stderr_and_l0_route.py",
    ):
        text = (repo_root / rel).read_text(encoding="utf-8")
        assert banned_cap_re.search(text) is None, f"INVENTED_CAP found in {rel}"
        assert local_win_re.search(text) is None, f"Windows local path found in {rel}"
        assert local_posix_re.search(text) is None, f"POSIX local path found in {rel}"
