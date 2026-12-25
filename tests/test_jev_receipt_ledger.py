"""Tests for scripts/jev_receipts.py."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import jev_receipts as jr


def _worker_append(args: tuple[str, int]) -> str:
    ledger_path, idx = args
    rec = jr.append_receipt(
        {"caller_scope": f"proc-{idx}", "modality": "text", "decision": "ok"},
        path=ledger_path,
    )
    return rec["call_id"]


def test_genesis_and_chain_append(tmp_path: Path) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    r1 = jr.append_receipt({"caller_scope": "unit", "modality": "text"}, path=ledger)
    r2 = jr.append_receipt(
        {"caller_scope": "unit", "modality": "text", "parent_event_id": r1["call_id"]},
        path=ledger,
    )

    assert r1["schema_version"] == jr.SCHEMA_VERSION
    assert r1["prev_receipt_sha256"] == jr.GENESIS_PREV_SHA256
    assert r2["prev_receipt_sha256"] == r1["receipt_sha256"]
    assert r1["provider"] == "typesafe"
    assert r1["image_digests"] == []
    assert r1["cache_hit"] is False
    assert r1["attempts"] == 0

    for field in jr.CANONICAL_FIELDS:
        assert field in r1

    res = jr.verify_receipt_chain(ledger)
    assert res["ok"] is True
    assert res["count"] == 2
    assert res["errors"] == []
    assert res["head_sha256"] == r2["receipt_sha256"]


def test_hash_tampering_detection(tmp_path: Path) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    jr.append_receipt({"caller_scope": "unit", "decision": "allow"}, path=ledger)
    line = json.loads(ledger.read_text(encoding="utf-8").strip())
    line["decision"] = "deny"
    ledger.write_text(jr.canonical_json(line) + "\n", encoding="utf-8")

    res = jr.verify_receipt_chain(ledger)
    assert res["ok"] is False
    assert any(e["error"] == "receipt_sha256_mismatch" for e in res["errors"])


def test_bom_detection(tmp_path: Path) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    jr.append_receipt({"caller_scope": "unit"}, path=ledger)
    ledger.write_bytes(b"\xef\xbb\xbf" + ledger.read_bytes())

    res = jr.verify_receipt_chain(ledger)
    assert res["ok"] is False
    assert any(e["error"] == "utf8_bom_detected" for e in res["errors"])


def test_schema_version_validation(tmp_path: Path) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    jr.append_receipt({"caller_scope": "unit"}, path=ledger)
    line = json.loads(ledger.read_text(encoding="utf-8").strip())
    line["schema_version"] = "2.0.0"
    payload = {k: v for k, v in line.items() if k != "receipt_sha256"}
    line["receipt_sha256"] = jr.canonical_sha256(payload)
    ledger.write_text(jr.canonical_json(line) + "\n", encoding="utf-8")

    res = jr.verify_receipt_chain(ledger)
    assert res["ok"] is False
    assert any(e["error"] == "invalid_schema_version" for e in res["errors"])


def test_rotation_and_cross_segment_anchor(tmp_path: Path) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    r1 = jr.append_receipt({"caller_scope": "rot-1"}, path=ledger, max_bytes=1)
    r2 = jr.append_receipt({"caller_scope": "rot-2"}, path=ledger, max_bytes=1)

    rotated_files = sorted(
        p for p in tmp_path.glob("jev_receipts.*.jsonl") if not p.name.endswith(".lock")
    )
    assert len(rotated_files) == 1

    lines = [
        json.loads(ln)
        for ln in ledger.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(lines) >= 2
    anchor = lines[0]
    assert anchor["record_type"] == "rotation_anchor"
    assert anchor["rotated_from"] == rotated_files[0].name
    assert anchor["prev_receipt_sha256"] == r1["receipt_sha256"]
    assert lines[1]["call_id"] == r2["call_id"]
    assert lines[1]["prev_receipt_sha256"] == anchor["receipt_sha256"]

    res = jr.verify_receipt_chain(ledger)
    assert res["ok"] is True
    assert res["count"] == 2
    assert res["head_sha256"] == r2["receipt_sha256"]


def test_concurrent_multithread_append_integrity(tmp_path: Path) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"

    def _run(i: int) -> str:
        rec = jr.append_receipt({"caller_scope": f"thread-{i}"}, path=ledger)
        return rec["call_id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        call_ids = list(pool.map(_run, range(24)))

    assert len(set(call_ids)) == len(call_ids)
    res = jr.verify_receipt_chain(ledger)
    assert res["ok"] is True
    assert res["count"] == 24


def test_concurrent_multiprocess_append_integrity(tmp_path: Path) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    tasks = [(str(ledger), i) for i in range(12)]
    with ProcessPoolExecutor(max_workers=4) as pool:
        call_ids = list(pool.map(_worker_append, tasks))

    assert len(set(call_ids)) == len(call_ids)
    res = jr.verify_receipt_chain(ledger)
    assert res["ok"] is True
    assert res["count"] == 12


def test_compute_image_digest_png_jpeg_bmp() -> None:
    # Minimal PNG header with IHDR 320x240
    png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 320, 240)
    d_png = jr.compute_image_digest(
        png, "frame.png", padded_from_px=[300, 200], tile_bbox_px=[0, 0, 320, 240]
    )
    assert d_png["sha256"] == hashlib.sha256(png).hexdigest()
    assert d_png["width_px"] == 320
    assert d_png["height_px"] == 240
    assert d_png["bytes"] == len(png)
    assert d_png["padded_from_px"] == [300, 200]
    assert d_png["tile_bbox_px"] == [0, 0, 320, 240]

    # Minimal JPEG with SOF0 640x480
    jpeg = b"\xff\xd8\xff\xc0" + struct.pack(">HBHH", 7, 8, 480, 640) + b"\xff\xd9"
    d_jpeg = jr.compute_image_digest(jpeg, "shot.jpg")
    assert d_jpeg["width_px"] == 640
    assert d_jpeg["height_px"] == 480

    # Minimal BMP (40-byte BITMAPINFOHEADER) 128x64
    bmp = b"BM" + (b"\x00" * 12) + struct.pack("<Iii", 40, 128, -64)
    d_bmp = jr.compute_image_digest(bmp, "icon.bmp")
    assert d_bmp["width_px"] == 128
    assert d_bmp["height_px"] == 64


def test_redact_error_summary() -> None:
    raw = (
        "Failed calling https://user:pass@api.example.com:8443/v1/eval?api_key=abc#frag\n"
        "Authorization: Bearer topsecret123 sk-1234567890abcdef "
        "token=my%20secret%21 "
        "at "
        + "C:\\"
        + "Users\\"
        + "alice\\proj\\file.py"
        + " and "
        + "/Us"
        + "ers/bob/app"
        + " and "
        + "/ho"
        + "me/carol/work"
    )
    out = jr.redact_error_summary(raw, max_len=240, extra_secrets=("my secret!",))
    assert out is not None
    assert "\n" not in out
    assert len(out) <= 240
    assert "user:pass" not in out
    assert "api_key=abc" not in out
    assert "#frag" not in out
    assert "topsecret123" not in out
    assert "sk-1234567890abcdef" not in out
    assert "my%20secret%21" not in out
    assert "alice" not in out
    assert "bob" not in out
    assert "carol" not in out
    assert "https://api.example.com:8443/v1/eval" in out


def test_hard_redaction_strips_forbidden_keys(tmp_path: Path) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    rec = jr.append_receipt(
        {
            "caller_scope": "unit",
            "state": "secret-state",
            "prompt": "secret-prompt",
            "diff_text": "secret-diff",
            "data_base64": "AAAA",
            "authorization": "Bearer xyz",
            "api_key": "sk-secret",
            "raw_response": "raw",
            "headers": {"X-Test": "1"},
        },
        path=ledger,
    )
    text = ledger.read_text(encoding="utf-8")
    for key in jr.FORBIDDEN_RAW_KEYS:
        assert key not in rec
        assert f'"{key}"' not in text


def test_find_receipt_helpers(tmp_path: Path) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    r1 = jr.append_receipt({"caller_scope": "a", "parent_event_id": "evt-1"}, path=ledger)
    r2 = jr.append_receipt({"caller_scope": "b", "parent_event_id": "evt-1"}, path=ledger)
    r3 = jr.append_receipt({"caller_scope": "c", "parent_event_id": "evt-2"}, path=ledger)

    assert jr.find_receipt_by_call_id(ledger, r2["call_id"]) == r2
    assert jr.find_receipt_by_call_id(ledger, "nonexistent") is None
    assert jr.find_receipts_by_parent(ledger, "evt-1") == [r1, r2]
    assert jr.find_receipts_by_parent(ledger, "evt-2") == [r3]


def test_uuidv7_monotonicity() -> None:
    ids = [jr.generate_uuidv7() for _ in range(100)]
    assert len(set(ids)) == len(ids)
    assert ids == sorted(ids)
    for uid in ids:
        assert len(uid) >= 32 and "-" in uid
        assert uid[14] == "7"


def test_cli_verify_exit_codes(tmp_path: Path) -> None:
    ledger = tmp_path / "jev_receipts.jsonl"
    script = str(ROOT / "scripts" / "jev_receipts.py")
    jr.append_receipt({"caller_scope": "cli"}, path=ledger)

    ok_proc = subprocess.run(
        [sys.executable, "-B", script, "verify", "--file", str(ledger)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0
    assert json.loads(ok_proc.stdout)["ok"] is True

    # Break the ledger
    ledger.write_text('{"bad": true}\n', encoding="utf-8")
    bad_proc = subprocess.run(
        [sys.executable, "-B", script, "verify", "--file", str(ledger)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode == 1
    assert json.loads(bad_proc.stdout)["ok"] is False
