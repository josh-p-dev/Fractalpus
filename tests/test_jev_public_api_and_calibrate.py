"""Tests for fractalpus.jev_adapter, fractalpus.jev_receipts, calibration, and doc lockstep."""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
from typing import Any
import zlib

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fractalpus.jev_adapter as ja  # noqa: E402
import fractalpus.jev_receipts as jr  # noqa: E402

EXPECTED_RECEIPTS_PUBLIC_SYMBOLS: tuple[str, ...] = (
    "DEFAULT_RECEIPT_LEDGER_PATH",
    "SCHEMA_VERSION",
    "GENESIS_PREV_SHA256",
    "DEFAULT_MAX_LEDGER_BYTES",
    "CANONICAL_FIELDS",
    "FORBIDDEN_RAW_KEYS",
    "canonical_json",
    "canonical_sha256",
    "generate_uuidv7",
    "compute_image_digest",
    "redact_error_summary",
    "append_receipt",
    "verify_receipt_chain",
    "find_receipt_by_call_id",
    "find_receipts_by_parent",
    "main",
)

EXPECTED_ADAPTER_REQUIRED_SYMBOLS: tuple[str, ...] = (
    "run_cli_jev_probe",
    "run_cli_jev_calibrate",
    "ask_pack",
    "DEFAULT_MODEL",
    "JevDecision",
)

EXPECTED_PROBE_KEYS: set[str] = {
    "ok",
    "mode",
    "model",
    "status",
    "latency_ms",
    "call_id",
    "input_tokens",
    "output_tokens",
    "receipts_path",
    "receipt_verified",
    "result",
    "error",
}


class _FakeHTTPResponse:
    """Minimal context-manager HTTP response stub for urllib.request.urlopen/opener."""

    def __init__(self, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self.headers = headers or {"Content-Type": "application/json"}

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


def _make_fake_opener(payload: dict[str, Any]) -> Any:
    def _open(req: Any, timeout: float = 5.0) -> _FakeHTTPResponse:
        return _FakeHTTPResponse(payload)

    return _open


def _make_tiny_png(width: int = 4, height: int = 3) -> bytes:
    """Build a valid minimal RGB PNG image using only stdlib struct + zlib."""

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        body = chunk_type + data
        crc = zlib.crc32(body) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + body + struct.pack(">I", crc)

    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_rows = b"".join(b"\x00" + (b"\x10\x20\x30" * width) for _ in range(height))
    idat = zlib.compress(raw_rows)
    return signature + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _sample_ok_response(model: str = "jev-1.16.0-answered") -> dict[str, Any]:
    return {
        "model": model,
        "answers": {
            "probe_ok": {
                "noul": 0.94,
            }
        },
        "usage": {
            "input_tokens": 42,
            "output_tokens": 8,
        },
    }


def _patch_api_key_available(monkeypatch: pytest.MonkeyPatch, fake_key: str = "sk-fake-test-key-0001") -> None:
    monkeypatch.setenv("JEV_API_KEY", fake_key)
    monkeypatch.setattr(ja._mod, "is_configured", lambda *a, **kw: True)
    monkeypatch.setattr(ja._mod, "resolve_api_key", lambda *a, **kw: (fake_key, "env"))


def _patch_api_key_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY_FILE", raising=False)
    monkeypatch.setattr(ja._mod, "is_configured", lambda *a, **kw: False)
    monkeypatch.setattr(ja._mod, "resolve_api_key", lambda *a, **kw: (None, "none"))


def test_public_imports_without_pythonpath_in_isolated_cwd(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    code = (
        "import json, sys; "
        f"root = {str(ROOT)!r}; "
        "scripts_dir = root + '/scripts'; "
        "sys.path.insert(0, root); "
        "assert all('scripts' not in p.replace('\\\\', '/').rstrip('/').split('/')[-1:] for p in sys.path); "
        "import fractalpus.jev_adapter as ja; "
        "import fractalpus.jev_receipts as jr; "
        "print(json.dumps({"
        "'ja_probe': callable(ja.run_cli_jev_probe), "
        "'ja_cal': callable(ja.run_cli_jev_calibrate), "
        "'ja_ask': callable(ja.ask_pack), "
        "'jr_append': callable(jr.append_receipt), "
        "'jr_verify': callable(jr.verify_receipt_chain), "
        "'ja_mod_same': ja.ask_pack is ja._mod.ask_pack, "
        "'jr_mod_same': jr.append_receipt is jr._mod.append_receipt"
        "}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    data = json.loads(proc.stdout.strip())
    assert data == {
        "ja_probe": True,
        "ja_cal": True,
        "ja_ask": True,
        "jr_append": True,
        "jr_verify": True,
        "ja_mod_same": True,
        "jr_mod_same": True,
    }


def test_jev_adapter_all_and_reexport_identity() -> None:
    all_set = set(ja.__all__)
    for sym in EXPECTED_ADAPTER_REQUIRED_SYMBOLS:
        assert sym in all_set, f"{sym!r} missing from fractalpus.jev_adapter.__all__"
        assert hasattr(ja, sym)

    for sym in ("ask_pack", "DEFAULT_MODEL", "JevDecision"):
        assert getattr(ja, sym) is getattr(ja._mod, sym)

    # Every public non-underscore attribute from _mod should be accessible and identical
    for name in dir(ja._mod):
        if name.startswith("_"):
            continue
        assert getattr(ja, name) is getattr(ja._mod, name)

    with pytest.raises(AttributeError):
        _ = ja.nonexistent_jev_adapter_symbol_xyz  # type: ignore[attr-defined]


def test_jev_receipts_all_and_reexport_identity() -> None:
    assert len(EXPECTED_RECEIPTS_PUBLIC_SYMBOLS) == 16
    assert set(EXPECTED_RECEIPTS_PUBLIC_SYMBOLS).issubset(set(jr.__all__))
    assert set(jr.__all__) == set(EXPECTED_RECEIPTS_PUBLIC_SYMBOLS)

    for sym in EXPECTED_RECEIPTS_PUBLIC_SYMBOLS:
        assert getattr(jr, sym) is getattr(jr._mod, sym)

    assert set(EXPECTED_RECEIPTS_PUBLIC_SYMBOLS).issubset(set(dir(jr)))
    with pytest.raises(AttributeError):
        _ = jr.nonexistent_jev_receipts_symbol_xyz  # type: ignore[attr-defined]


def test_run_cli_jev_probe_text_success_and_receipt_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    _patch_api_key_available(monkeypatch)
    monkeypatch.setattr(
        ja._mod.urllib.request,
        "urlopen",
        _make_fake_opener(_sample_ok_response("jev-1.16.0-text")),
    )

    res = ja.run_cli_jev_probe(
        repo_root=tmp_path,
        mode="text",
        prompt="Is 2 + 2 equal to 4?",
        receipts_path=ledger,
    )

    assert EXPECTED_PROBE_KEYS.issubset(set(res.keys()))
    assert res["ok"] is True
    assert res["mode"] == "text"
    assert res["status"] == "ok"
    assert res["model"] == "jev-1.16.0-text"
    assert isinstance(res["latency_ms"], int) and res["latency_ms"] >= 0
    assert isinstance(res["call_id"], str) and res["call_id"]
    assert res["input_tokens"] == 42
    assert res["output_tokens"] == 8
    assert Path(res["receipts_path"]) == ledger
    assert res["receipt_verified"] is True
    assert isinstance(res["result"], dict)
    assert res["error"] is None

    chain = jr.verify_receipt_chain(ledger)
    assert chain["ok"] is True
    assert chain["count"] == 1


def test_run_cli_jev_probe_invalid_mode(tmp_path: Path) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    res = ja.run_cli_jev_probe(
        repo_root=tmp_path,
        mode="audio",
        receipts_path=ledger,
    )
    assert EXPECTED_PROBE_KEYS.issubset(set(res.keys()))
    assert res["ok"] is False
    assert res["mode"] == "audio"
    assert res["status"] == "invalid"
    assert res["receipt_verified"] is False
    assert isinstance(res["error"], str) and res["error"]
    assert not ledger.exists()


def test_run_cli_jev_probe_vision_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    width, height = 6, 4
    raw_png = _make_tiny_png(width=width, height=height)
    img_path = tmp_path / "sample.png"
    img_path.write_bytes(raw_png)
    ledger = tmp_path / "vision_receipts.jsonl"

    _patch_api_key_available(monkeypatch)
    monkeypatch.setattr(
        ja._mod.urllib.request,
        "urlopen",
        _make_fake_opener(_sample_ok_response("jev-1.16.0-vision")),
    )

    res = ja.run_cli_jev_probe(
        repo_root=tmp_path,
        mode="vision",
        image=img_path,
        receipts_path=ledger,
    )

    assert res["ok"] is True
    assert res["mode"] == "vision"
    assert res["status"] == "ok"
    assert res["model"] == "jev-1.16.0-vision"
    assert res["original_dimensions"] == [width, height]
    assert res["sent_dimensions"] == [width, height]
    assert isinstance(res["image_digests"], list) and len(res["image_digests"]) == 1
    digest = res["image_digests"][0]
    assert digest["sha256"] == hashlib.sha256(raw_png).hexdigest()
    assert digest["width_px"] == width
    assert digest["height_px"] == height
    assert res["receipt_verified"] is True
    assert res["error"] is None

    chain = jr.verify_receipt_chain(ledger)
    assert chain["ok"] is True
    assert chain["count"] == 1


def test_run_cli_jev_probe_vision_missing_image(tmp_path: Path) -> None:
    ledger = tmp_path / "missing_img_receipts.jsonl"
    missing_img = tmp_path / "does_not_exist.png"
    res = ja.run_cli_jev_probe(
        repo_root=tmp_path,
        mode="vision",
        image=missing_img,
        receipts_path=ledger,
    )
    assert res["ok"] is False
    assert res["mode"] == "vision"
    assert res["status"] == "invalid"
    assert res["original_dimensions"] is None
    assert res["sent_dimensions"] is None
    assert res["image_digests"] == []
    assert res["receipt_verified"] is False
    assert isinstance(res["error"], str) and res["error"]
    assert "Traceback" not in res["error"]


def test_run_cli_jev_probe_vision_missing_api_key_graceful_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_png = _make_tiny_png(width=2, height=2)
    img_path = tmp_path / "tiny.png"
    img_path.write_bytes(raw_png)
    ledger = tmp_path / "no_key_receipts.jsonl"

    _patch_api_key_unavailable(monkeypatch)

    res = ja.run_cli_jev_probe(
        repo_root=tmp_path,
        mode="vision",
        image=img_path,
        receipts_path=ledger,
    )
    assert res["ok"] is False
    assert res["mode"] == "vision"
    assert res["status"] == "unavailable"
    assert isinstance(res["error"], str) and res["error"]
    assert "Traceback" not in res["error"]
    assert "sk-" not in res["error"]
    assert "Bearer " not in res["error"]


@pytest.mark.parametrize("bad_alpha", [0.0, 1.0, -0.1, float("nan"), float("inf"), True])
def test_run_cli_jev_calibrate_invalid_alpha(tmp_path: Path, bad_alpha: float | bool) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    res = ja.run_cli_jev_calibrate(
        repo_root=tmp_path,
        receipts_path=ledger,
        alpha=bad_alpha,  # type: ignore[arg-type]
    )
    assert res["ok"] is False
    assert res["status"] == "invalid"
    assert isinstance(res["error"], str) and res["error"]


def test_run_cli_jev_calibrate_missing_receipts(tmp_path: Path) -> None:
    ledger = tmp_path / "nonexistent_receipts.jsonl"
    res = ja.run_cli_jev_calibrate(
        repo_root=tmp_path,
        receipts_path=ledger,
        alpha=0.1,
    )
    assert res["ok"] is True
    assert res["status"] == "no_receipts"
    assert res["receipts_total"] == 0
    assert res["calibrated_samples"] == 0
    assert res["chain_valid"] is True
    assert res["alpha"] == pytest.approx(0.1)
    assert res["quantile_threshold"] is None
    assert res["abstain_rate"] is None
    assert res["gate"] == "ConformalGate"
    assert res["decision_type"] == "ConformalDecision"
    assert res["chain_errors"] == []
    assert res["error"] is None


def test_run_cli_jev_calibrate_insufficient_samples(tmp_path: Path) -> None:
    ledger = tmp_path / "few_receipts.jsonl"
    jr.append_receipt(
        {"caller_scope": "unit", "modality": "text", "status": "ok", "confidence": 0.9},
        path=ledger,
    )
    jr.append_receipt(
        {"caller_scope": "unit", "modality": "vision", "status": "ok", "score": 0.8},
        path=ledger,
    )

    res = ja.run_cli_jev_calibrate(
        repo_root=tmp_path,
        receipts_path=ledger,
        alpha=0.1,
    )
    assert res["ok"] is True
    assert res["status"] == "insufficient_samples"
    assert res["receipts_total"] == 2
    assert res["calibrated_samples"] == 2
    assert res["quantile_threshold"] is None
    assert res["chain_valid"] is True
    assert res["gate"] == "ConformalGate"
    assert res["decision_type"] == "ConformalDecision"
    assert res["error"] is None


def test_run_cli_jev_calibrate_calibrated_mixed_receipts(tmp_path: Path) -> None:
    ledger = tmp_path / "real_receipts.jsonl"
    rows = [
        {"caller_scope": "t1", "modality": "text", "status": "ok", "confidence": 0.95},
        {"caller_scope": "t2", "modality": "text", "status": "ok", "score": 0.88},
        {"caller_scope": "t3", "modality": "text", "status": "ok", "confidence": 0.91},
        {"caller_scope": "t4", "modality": "vision", "status": "ok", "confidence": 0.84},
        {"caller_scope": "t5", "modality": "vision", "status": "ok", "score": 0.79},
        {"caller_scope": "t6", "modality": "text", "status": "unavailable", "error_code": "http_529"},
        {"caller_scope": "t7", "modality": "text", "status": "ok", "confidence": 0.92},
    ]
    for row in rows:
        jr.append_receipt(row, path=ledger)

    res = ja.run_cli_jev_calibrate(
        repo_root=tmp_path,
        receipts_path=ledger,
        alpha=0.1,
    )
    assert res["ok"] is True
    assert res["status"] == "calibrated"
    assert res["receipts_total"] == len(rows)
    assert res["calibrated_samples"] >= 5
    assert res["chain_valid"] is True
    assert res["quantile_threshold"] is not None
    assert math.isfinite(res["quantile_threshold"])
    assert res["abstain_rate"] is not None
    assert 0.0 <= res["abstain_rate"] <= 1.0
    assert res["gate"] == "ConformalGate"
    assert res["decision_type"] == "ConformalDecision"
    assert res["chain_errors"] == []
    assert res["error"] is None
    assert "unit_fix" in res["tiers"]
    assert "cul_ui" in res["tiers"]


def test_run_cli_jev_calibrate_tampered_chain_fails_closed(tmp_path: Path) -> None:
    ledger = tmp_path / "tampered_receipts.jsonl"
    for idx in range(5):
        jr.append_receipt(
            {"caller_scope": f"t{idx}", "modality": "text", "status": "ok", "confidence": 0.9},
            path=ledger,
        )

    lines = [ln for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    first = json.loads(lines[0])
    first["confidence"] = 0.01
    lines[0] = jr.canonical_json(first)
    ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

    res = ja.run_cli_jev_calibrate(
        repo_root=tmp_path,
        receipts_path=ledger,
        alpha=0.1,
    )
    assert res["chain_valid"] is False
    assert res["ok"] is False
    assert isinstance(res["chain_errors"], list) and len(res["chain_errors"]) >= 1


def test_canonical_fields_parity_with_ask_pack_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    _patch_api_key_available(monkeypatch, fake_key="sk-parity-secret-9999")

    answered_model = "jev-1.16.0-parity"
    requested_model = "jev-1.16.0"
    decision = ja.ask_pack(
        {"task": "parity_check", "prompt": "secret raw state should never leak"},
        [{"id": "probe_ok", "type": "noul", "instructions": "Is this ok?"}],
        model=requested_model,
        opener=_make_fake_opener(_sample_ok_response(answered_model)),
        caller_scope="test.parity",
        receipt_ledger_path=ledger,
        emit_receipt=True,
    )
    assert decision.status == "ok"
    assert decision.receipt_emitted is True

    lines = [ln for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    record = json.loads(lines[0])

    extra_keys = set(record.keys()) - set(jr.CANONICAL_FIELDS)
    assert extra_keys == set(), f"Undocumented extra keys in receipt: {sorted(extra_keys)}"
    assert set(jr.FORBIDDEN_RAW_KEYS).isdisjoint(record.keys())
    assert record["model"] == answered_model
    assert record["answered_model"] == answered_model
    assert record["requested_model"] == requested_model
    assert record["status"] == "ok"

    # Also verify model falls back to requested_model when answered_model is None
    _patch_api_key_unavailable(monkeypatch)
    fail_decision = ja.ask_pack(
        {"task": "parity_fallback"},
        [{"id": "probe_ok", "type": "noul", "instructions": "Is this ok?"}],
        model=requested_model,
        caller_scope="test.parity.fail",
        receipt_ledger_path=ledger,
        emit_receipt=True,
    )
    assert fail_decision.status == "unavailable"
    lines = [ln for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2
    fail_record = json.loads(lines[1])
    assert set(fail_record.keys()) - set(jr.CANONICAL_FIELDS) == set()
    assert set(jr.FORBIDDEN_RAW_KEYS).isdisjoint(fail_record.keys())
    assert fail_record["answered_model"] is None
    assert fail_record["model"] == requested_model


def test_cul_skill_doc_lockstep() -> None:
    skill_path = ROOT / "skills" / "cul" / "SKILL.md"
    text = skill_path.read_text(encoding="utf-8")

    assert "image_digests[].sha256" in text
    assert "screenshot_sha256" not in text

    receipt_lines = [ln for ln in text.splitlines() if ".ops/jev_receipts.jsonl" in ln]
    assert receipt_lines, "Expected a line documenting .ops/jev_receipts.jsonl in skills/cul/SKILL.md"
    receipt_bullet = " ".join(receipt_lines)
    assert "ts_utc" in receipt_bullet
    assert "prev_receipt_sha256" in receipt_bullet
    assert "receipt_sha256" in receipt_bullet
    assert "timestamp_utc" not in receipt_bullet
