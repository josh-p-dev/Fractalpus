"""Behavioral, parity, and live-entrypoint tests for `airlock_hash_s0`."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.capsules.airlock import (
    audit_capsule_airlock,
    precheck_capsule_airlock_text,
)
from fractalpus.capsules.native_airlock_hash_bridge import (
    _resolve_native_binary,
    evaluate_airlock_hash,
    evaluate_airlock_hash_stdlib,
    fnv1a64_hex,
)


def test_stdlib_clean_payload() -> None:
    verdict = evaluate_airlock_hash_stdlib({"text": "hello pure blood airlock", "label": "clean"})
    assert verdict["ok"] is True
    assert verdict["backend"] == "python_stdlib_fallback"
    assert verdict["clean"] is True
    assert verdict["findings_count"] == 0
    assert verdict["reason_codes"] == []
    assert len(verdict["digest_fnv1a64"]) == 16
    assert verdict["digest_fnv1a64"] == fnv1a64_hex("hello pure blood airlock")
    assert verdict["byte_len"] == len(b"hello pure blood airlock")


def test_stdlib_dirty_payload() -> None:
    fake_tok = "gh" + "p_0123456789abcdef"
    fake_home = "/ho" + "me/alice/notes.md"
    verdict = evaluate_airlock_hash_stdlib(
        {"text": f"{fake_tok} {fake_home}", "label": "dirty"}
    )
    assert verdict["ok"] is True
    assert verdict["clean"] is False
    assert verdict["findings_count"] == 2
    assert "GITHUB_TOKEN" in verdict["reason_codes"]
    assert "LINUX_HOME_PATH" in verdict["reason_codes"]


def test_live_caller_in_airlock() -> None:
    pre = precheck_capsule_airlock_text("safe capsule text", label="unit")
    assert pre["ok"] is True
    assert pre["clean"] is True
    assert len(pre["digest_fnv1a64"]) == 16

    report = audit_capsule_airlock("safe capsule text")
    assert report.clean is True
    assert report.findings_count == 0


def test_native_fallback_on_missing_binary() -> None:
    verdict = evaluate_airlock_hash(
        {"text": "fallback check", "label": "fb"},
        binary_path="/nonexistent/path/to/airlock_hash_s0",
    )
    assert verdict["ok"] is True
    assert verdict["backend"] == "python_stdlib_fallback"
    assert verdict["clean"] is True


def test_native_binary_parity_when_available() -> None:
    binary = _resolve_native_binary()
    if not binary:
        return

    payload = {"text": "parity check text", "label": "parity"}
    stdlib_v = evaluate_airlock_hash_stdlib(payload)
    native_v = evaluate_airlock_hash(payload, binary_path=binary)

    assert native_v["ok"] is True
    assert native_v["clean"] == stdlib_v["clean"]
    assert native_v["findings_count"] == stdlib_v["findings_count"]
    assert native_v["digest_fnv1a64"] == stdlib_v["digest_fnv1a64"]
    assert native_v["byte_len"] == stdlib_v["byte_len"]

    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    proc = subprocess.run(
        [binary, "eval"],
        input=b"{not valid json",
        capture_output=True,
        timeout=2.0,
        check=False,
        creationflags=no_window,
    )
    assert proc.returncode == 1
    err = json.loads(proc.stdout.decode("utf-8").strip())
    assert err["ok"] is False
    assert err["clean"] is False
    assert Path(binary).is_file()
