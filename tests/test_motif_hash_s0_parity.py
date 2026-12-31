"""Parity & contract tests for Pure-Blood S0 ``motif_hash_s0`` vs Python fallback."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import native_motif_hash_bridge as bridge
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_native_cli(binary: Path, args: list[str], *, input_text: str | None = None) -> tuple[int, dict[str, Any]]:
    kwargs = windows_silent_subprocess_kwargs()
    proc = subprocess.run(
        [str(binary), *args],
        input=input_text,
        text=True,
        capture_output=True,
        timeout=15.0,
        check=False,
        **kwargs,
    )
    out = (proc.stdout or "").strip()
    assert out, f"expected JSON stdout from {binary} {args}, got empty (stderr={proc.stderr!r})"
    return proc.returncode, json.loads(out)


def _sample_parity_batch() -> dict[str, Any]:
    return {
        "motifs": [
            {
                "id": "m1",
                "steps": [
                    {
                        "action": "  Read  ",
                        "tool": "FS",
                        "params": (
                            "at=2026-01-02T03:04:05.123Z "
                            "id=550e8400-e29b-41d4-a716-446655440000 "
                            "win=C:\\tmp\\a.txt posix=/var/log/x.log big=123456 small=12345"
                        ),
                    }
                ],
            },
            {
                "id": "m2",
                "steps": [
                    {
                        "action": "read",
                        "tool": "fs",
                        "params": (
                            "at=2026-12-31t23:59:59+05:30 "
                            "id=11111111-2222-3333-4444-555555555555 "
                            "win=D:/work/b.txt posix=/opt/app/y.log big=987654321 small=12345"
                        ),
                    }
                ],
            },
            {
                "id": "m3",
                "steps": [
                    {"action": "run", "tool": "ui", "params": "hello 世界 café 🚀"},
                    {"action": "check", "tool": "cli", "params": "k=v&x=[1,2]{3}"},
                ],
            },
            {"id": "m4", "steps": []},
        ]
    }


def test_python_reference_fnv1a_known_vectors() -> None:
    assert bridge.fnv1a_64("") == 14695981039346656037
    assert bridge.fnv1a_64_hex("") == "cbf29ce484222325"
    assert bridge.fnv1a_64_hex("a") == "af63dc4c8601ec8c"
    assert bridge.fnv1a_64_hex("foobar") == "85944171f73967e8"


def test_python_reference_canonicalization_and_dedup() -> None:
    batch = _sample_parity_batch()
    receipt = bridge.evaluate_batch(batch, prefer_native=False)
    assert receipt["ok"] is True
    assert receipt["engine"] == bridge.BACKEND_PYTHON
    assert receipt["evaluated"] == 4
    assert receipt["unique_count"] == 3
    assert receipt["groups"][0]["count"] == 2
    assert receipt["groups"][0]["ids"] == ["m1", "m2"]
    assert receipt["fingerprints"][0]["hash_hex"] == receipt["fingerprints"][1]["hash_hex"]
    assert receipt["fingerprints"][0]["canonical_sequence"] == (
        "read|fs|at=<ts> id=<uuid> win=<path> posix=<path> big=<num> small=12345"
    )
    assert receipt["fingerprints"][3]["hash_hex"] == "cbf29ce484222325"


def test_python_reference_malformed_and_unknown_command() -> None:
    bad = bridge.evaluate_batch_json("{not valid json", prefer_native=False)
    assert bad["ok"] is False
    assert bad["error"] == "malformed_json"
    assert bridge.main(["unknown-cmd"]) == 2


def test_native_motif_hash_s0_cli_parity_and_latency() -> None:
    binary = bridge.resolve_motif_hash_s0_binary(repo_root=REPO_ROOT)
    if binary is None:
        checked = [str(REPO_ROOT / rel) for rel in bridge._NATIVE_CANDIDATE_RELPATHS]
        pytest.skip(f"compiled motif_hash_s0 binary not present on host; checked: {checked}")

    code, health = _run_native_cli(binary, ["--health"])
    assert code == 0
    assert health["ok"] is True
    assert health["package"] == "motif_hash_s0"
    assert health["engine"] == "blood_s0"
    assert health["unsafe_used"] is False
    assert health["crypto_std_used"] is False

    batch = _sample_parity_batch()
    payload = json.dumps(batch, separators=(",", ":"))

    t0 = time.perf_counter()
    py_receipt = bridge.evaluate_batch(batch, prefer_native=False)
    py_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    native_code, native_receipt = _run_native_cli(binary, ["hash"], input_text=payload)
    native_ms = (time.perf_counter() - t1) * 1000.0

    assert native_code == 0
    assert native_receipt["ok"] is True
    assert native_receipt["engine"] == "blood_s0"
    assert native_receipt["evaluated"] == py_receipt["evaluated"]
    assert native_receipt["unique_count"] == py_receipt["unique_count"]
    assert native_receipt["fingerprints"] == py_receipt["fingerprints"]
    assert native_receipt["groups"] == py_receipt["groups"]
    assert py_ms >= 0.0 and native_ms >= 0.0

    bad_code, bad_receipt = _run_native_cli(binary, ["eval"], input_text="{broken")
    assert bad_code == 2
    assert bad_receipt["ok"] is False
    assert bad_receipt["error"] == "malformed_json"

    unk_code, unk_receipt = _run_native_cli(binary, ["unknown-cmd"])
    assert unk_code == 2
    assert unk_receipt["ok"] is False
    assert unk_receipt["error"] == "unknown_command"
