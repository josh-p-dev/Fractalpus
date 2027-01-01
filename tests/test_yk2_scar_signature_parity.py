"""Parity and contract tests for YK2 scar_dedup_s0 scar_signature."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "scar_dedup_s0"
SRC_DIR = CRATE_DIR / "src"

SCAR_SIGNATURE_BLOOD = SRC_DIR / "scar_signature.blood"
MAIN_BLOOD = SRC_DIR / "main.blood"
TESTS_BLOOD = CRATE_DIR / "tests" / "scar_dedup_s0_tests.blood"

REQUIRED_SYMBOLS = (
    "namespace scar_dedup_s0",
    "ScarSignatureEntry",
    "ScarSignatureGroup",
    "ScarSignatureResponse",
    "normalize_scar_signature",
    "dedup_scar_signatures",
    "std.SecureMap",
)

REQUIRED_REASONS = (
    "empty_scar",
    "duplicate_signature",
    "unique_signature",
)

FORBIDDEN_MARKERS = (
    "#[test]",
    "@test",
    "pub mod",
    "std.Unsafe",
)

_U64_MASK = 0xFFFFFFFFFFFFFFFF
_FNV_PRIME = 0x00000100000001B3
_FNV_OFFSET_1 = 0xCBF29CE484222325
_FNV_OFFSET_2 = 0x84222325CBF29CE4


def _find_scar_dedup_s0_binary() -> Path | None:
    binary_names = ("scar_dedup_s0.exe", "scar_dedup_s0")
    for name in binary_names:
        direct = CRATE_DIR / name
        if direct.is_file():
            return direct
    search_roots = (
        REPO_ROOT / "fractalpus-native" / "target",
        CRATE_DIR / "target",
    )
    for root in search_roots:
        if not root.is_dir():
            continue
        for name in binary_names:
            for candidate in sorted(root.rglob(name)):
                if candidate.is_file():
                    return candidate
    return None


def _run_scar_dedup_s0(binary: Path, payload: str) -> tuple[int, dict[str, object]]:
    proc = subprocess.run(
        [str(binary)],
        input=payload.encode("utf-8"),
        capture_output=True,
        timeout=15,
        check=False,
    )
    data = json.loads(proc.stdout.decode("utf-8").strip())
    assert isinstance(data, dict)
    return proc.returncode, data


def _is_ascii_ws(b: int) -> bool:
    return b in (32, 9, 10, 13)


def _ascii_lower_byte(b: int) -> int:
    if 65 <= b <= 90:
        return b + 32
    return b


def _strip_leading_bom_bytes(data: bytes) -> int:
    i = 0
    end = len(data)
    while i + 3 <= end and data[i] == 0xEF and data[i + 1] == 0xBB and data[i + 2] == 0xBF:
        i += 3
    return i


def _normalize_field(s: str, *, replace_backslash: bool, collapse_ws: bool) -> str:
    raw = s.encode("utf-8")
    n = len(raw)
    start = _strip_leading_bom_bytes(raw)
    while start < n and _is_ascii_ws(raw[start]):
        start += 1
    end = n
    while end > start and _is_ascii_ws(raw[end - 1]):
        end -= 1
    if start >= end:
        return ""
    out = bytearray()
    in_ws = False
    for b in raw[start:end]:
        if collapse_ws and _is_ascii_ws(b):
            if not in_ws:
                out.append(32)
                in_ws = True
        else:
            in_ws = False
            if replace_backslash and b == 92:
                out.append(47)
            else:
                out.append(_ascii_lower_byte(b))
    return bytes(out).decode("utf-8")


def _canonicalize_scar(scar: dict[str, str]) -> str:
    file_s = _normalize_field(scar.get("file", ""), replace_backslash=True, collapse_ws=False)
    sym_s = _normalize_field(scar.get("symbol", ""), replace_backslash=False, collapse_ws=False)
    err_s = _normalize_field(scar.get("error_signature", ""), replace_backslash=False, collapse_ws=True)
    mast_s = _normalize_field(scar.get("mast_category", ""), replace_backslash=False, collapse_ws=False)
    file_b = file_s.encode("utf-8")
    sym_b = sym_s.encode("utf-8")
    err_b = err_s.encode("utf-8")
    mast_b = mast_s.encode("utf-8")
    return f"{len(file_b)}:{file_s}|{len(sym_b)}:{sym_s}|{len(err_b)}:{err_s}|{len(mast_b)}:{mast_s}"


def _fnv1a_dual_128(canonical: str) -> str:
    h1 = _FNV_OFFSET_1
    h2 = _FNV_OFFSET_2
    for b in canonical.encode("utf-8"):
        h1 = ((h1 ^ b) * _FNV_PRIME) & _U64_MASK
        h2 = ((h2 ^ (b ^ 0x5A)) * _FNV_PRIME) & _U64_MASK
    return f"{h1:016x}{h2:016x}"


def _normalize_scar_signature_ref(scar: dict[str, str]) -> tuple[str, str, bool]:
    canonical = _canonicalize_scar(scar)
    if canonical == "0:|0:|0:|0:":
        return "", canonical, True
    return _fnv1a_dual_128(canonical), canonical, False


def _dedup_scar_signatures_ref(scars: list[dict[str, str]]) -> dict[str, object]:
    sig_to_group: dict[str, int] = {}
    entries: list[dict[str, object]] = []
    groups: list[dict[str, object]] = []
    unique_count = 0
    duplicate_count = 0
    empty_count = 0

    for idx, scar in enumerate(scars):
        sig, canonical, is_empty = _normalize_scar_signature_ref(scar)
        if is_empty:
            empty_count += 1
            entries.append(
                {
                    "index": idx,
                    "signature": "",
                    "canonical": canonical,
                    "is_empty": True,
                    "is_duplicate": False,
                    "first_index": idx,
                    "reason": "empty_scar",
                }
            )
        elif sig in sig_to_group:
            group_idx = sig_to_group[sig]
            group = groups[group_idx]
            indices = group["indices"]
            assert isinstance(indices, list)
            first_idx = indices[0]
            group["count"] = int(group["count"]) + 1  # type: ignore[arg-type]
            indices.append(idx)
            duplicate_count += 1
            entries.append(
                {
                    "index": idx,
                    "signature": sig,
                    "canonical": canonical,
                    "is_empty": False,
                    "is_duplicate": True,
                    "first_index": first_idx,
                    "reason": "duplicate_signature",
                }
            )
        else:
            sig_to_group[sig] = len(groups)
            groups.append(
                {
                    "signature": sig,
                    "canonical": canonical,
                    "count": 1,
                    "indices": [idx],
                }
            )
            unique_count += 1
            entries.append(
                {
                    "index": idx,
                    "signature": sig,
                    "canonical": canonical,
                    "is_empty": False,
                    "is_duplicate": False,
                    "first_index": idx,
                    "reason": "unique_signature",
                }
            )

    return {
        "ok": True,
        "backend": "native_blood_s0",
        "schema_version": "1.0",
        "total": len(entries),
        "unique_count": unique_count,
        "duplicate_count": duplicate_count,
        "empty_count": empty_count,
        "entries": entries,
        "groups": groups,
        "error_code": "",
        "error": "",
    }


def test_scar_signature_source_contract() -> None:
    assert SCAR_SIGNATURE_BLOOD.is_file(), f"Missing {SCAR_SIGNATURE_BLOOD}"
    src = SCAR_SIGNATURE_BLOOD.read_text(encoding="utf-8")

    for symbol in REQUIRED_SYMBOLS:
        assert symbol in src, f"Missing symbol declaration: {symbol}"

    for reason in REQUIRED_REASONS:
        assert reason in src, f"Missing reason string: {reason}"

    for marker in FORBIDDEN_MARKERS:
        assert marker not in src, f"Forbidden marker present in .blood source: {marker}"


def test_main_blood_scar_signature_wiring_contract() -> None:
    assert MAIN_BLOOD.is_file(), f"Missing {MAIN_BLOOD}"
    src = MAIN_BLOOD.read_text(encoding="utf-8")

    for token in (
        '"scar_signature"',
        '"dedup_signatures"',
        "dedup_scar_signatures",
        '"INVALID_JSON"',
        '"INTERNAL_ERROR"',
    ):
        assert token in src, f"Missing main.blood wiring token: {token}"


def test_scar_dedup_s0_tests_blood_contract() -> None:
    assert TESTS_BLOOD.is_file(), f"Missing {TESTS_BLOOD}"
    src = TESTS_BLOOD.read_text(encoding="utf-8")

    matches = re.findall(r"pub\s+fn\s+test_scar_signature_[a-zA-Z0-9_]+\s*\(\s*\)\s*->\s*u8", src)
    assert matches, "Expected at least one pub fn test_scar_signature_*() -> u8 test function"
    assert "#[test]" not in src, "Rust #[test] attribute is forbidden in .blood tests"
    assert "@test" not in src, "@test attribute is forbidden in .blood tests"


def test_scar_signature_binary_parity() -> None:
    binary = _find_scar_dedup_s0_binary()
    if binary is None:
        pytest.skip("Compiled scar_dedup_s0 binary not found in target directories")

    batch_scars = [
        {
            "file": "\ufeffSrc\\Core\\Engine.Blood",
            "symbol": " Run_Step ",
            "error_signature": "  Error:\tTimeout\r\n  after   5s  ",
            "mast_category": "Timeout",
        },
        {
            "file": "src/core/engine.blood",
            "symbol": "run_step",
            "error_signature": "error: timeout after 5s",
            "mast_category": "timeout",
        },
        {
            "file": "",
            "symbol": "",
            "error_signature": "",
            "mast_category": "",
        },
        {
            "file": "  \t\r\n",
            "symbol": "\ufeff   ",
            "error_signature": "\n\t  ",
            "mast_category": " ",
        },
        {
            "file": "src/other/mod.blood",
            "symbol": "handle",
            "error_signature": "panic: index out of bounds",
            "mast_category": "panic",
        },
        {
            "file": "SRC\\CORE\\ENGINE.BLOOD",
            "symbol": "RUN_STEP",
            "error_signature": "ERROR: TIMEOUT   AFTER\t5S",
            "mast_category": "TIMEOUT",
        },
    ]

    expected_batch = _dedup_scar_signatures_ref(batch_scars)

    # 1. Primary op: scar_signature
    rc, actual = _run_scar_dedup_s0(
        binary,
        json.dumps({"op": "scar_signature", "scars": batch_scars}),
    )
    assert rc == 0
    assert actual == expected_batch

    # 2. Alias op: dedup_signatures
    rc, alias_actual = _run_scar_dedup_s0(
        binary,
        json.dumps({"op": "dedup_signatures", "scars": batch_scars}),
    )
    assert rc == 0
    assert alias_actual == expected_batch

    # 3. Single-scar field with omitted scars
    single_scar = {
        "file": "\ufeffLib\\Net\\Client.Blood",
        "symbol": "Connect",
        "error_signature": "Connection   Reset\tBy Peer",
        "mast_category": "Network",
    }
    rc, single_actual = _run_scar_dedup_s0(
        binary,
        json.dumps({"op": "scar_signature", "scar": single_scar}),
    )
    assert rc == 0
    assert single_actual == _dedup_scar_signatures_ref([single_scar])

    # 4. Empty batch
    rc, empty_actual = _run_scar_dedup_s0(
        binary,
        json.dumps({"op": "scar_signature", "scars": []}),
    )
    assert rc == 0
    assert empty_actual == _dedup_scar_signatures_ref([])

    # 5. Malformed JSON
    rc, err_actual = _run_scar_dedup_s0(binary, "{not valid json")
    assert rc == 1
    assert err_actual["ok"] is False
    assert err_actual["error_code"] == "INVALID_JSON"
