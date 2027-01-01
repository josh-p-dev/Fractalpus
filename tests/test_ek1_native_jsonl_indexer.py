"""Tests for the Pure-Blood S0 JSONL ledger indexer (`ledger_indexer_s0`)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = REPO_ROOT / "fractalpus-native" / "ledger_indexer_s0"
UNSEEDED_COLLECTION_RE = re.compile(r"\b(?:Map|Set)\.new\s*\(")
FORBIDDEN_CAP_RE = re.compile(r"\b(?:HARD_CAP_\w+|MAX_WORKERS|MAX_TABS)\b")


def _find_binary() -> Path | None:
    """Locate the compiled release binary for `ledger_indexer_s0` if present."""
    name = "ledger_indexer_s0.exe" if os.name == "nt" else "ledger_indexer_s0"
    for candidate in (PKG_DIR / name, PKG_DIR / "target" / "release" / name):
        if candidate.is_file():
            return candidate
    return None


def _require_binary() -> Path:
    binary = _find_binary()
    if binary is None:
        pytest.skip("ledger_indexer_s0 release binary is not built yet")
    return binary


def _run_cli(binary: Path, *args: str) -> dict[str, object]:
    proc = subprocess.run(
        [str(binary), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed ({proc.returncode}): {proc.stderr.strip()}"
    return json.loads(proc.stdout.strip())


def _python_oracle(
    path: Path,
    *,
    overlay_id: str = "",
    verified: bool | None = None,
    skill_id: str = "",
    tail: int | None = None,
) -> dict[str, object]:
    """Pure-Python streaming oracle matching the `ledger_indexer_s0` contract."""
    raw_lines = path.read_bytes().splitlines()
    non_empty = [ln.strip() for ln in raw_lines if ln.strip()]
    if tail is not None:
        non_empty = non_empty[-tail:] if tail > 0 else []

    total_rows = 0
    valid_rows = 0
    malformed_rows = 0
    matched_rows = 0
    overlay_id_non_empty = 0
    verified_true = 0
    tail_lines: list[str] = []

    for line_bytes in non_empty:
        total_rows += 1
        try:
            text = line_bytes.decode("utf-8")
            obj = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            malformed_rows += 1
            continue

        if not isinstance(obj, dict):
            malformed_rows += 1
            continue

        valid_rows += 1
        row_overlay = obj.get("overlay_id")
        row_overlay_str = row_overlay if isinstance(row_overlay, str) else ""
        row_verified = obj.get("verified")
        row_verified_val = row_verified if isinstance(row_verified, bool) else None
        row_skill = obj.get("skill_id")
        row_skill_str = row_skill if isinstance(row_skill, str) else ""

        if overlay_id and overlay_id not in row_overlay_str:
            continue
        if verified is not None and row_verified_val is not verified:
            continue
        if skill_id and skill_id not in row_skill_str:
            continue

        matched_rows += 1
        if row_overlay_str:
            overlay_id_non_empty += 1
        if row_verified_val is True:
            verified_true += 1
        if tail is not None:
            tail_lines.append(text)

    return {
        "total_rows": total_rows,
        "valid_rows": valid_rows,
        "malformed_rows": malformed_rows,
        "matched_rows": matched_rows,
        "overlay_id_non_empty": overlay_id_non_empty,
        "verified_true": verified_true,
        "tail_lines": tail_lines,
    }


def _write_100k_ledger(path: Path) -> int:
    """Write 100,000 synthetic JSONL rows including known malformed lines."""
    malformed_count = 0
    lines: list[str] = []
    for i in range(100_000):
        if i % 25_000 == 12_345:
            lines.append('{"overlay_id":"ov-trunc","verified":true')
            malformed_count += 1
            continue

        mod = i % 5
        if mod == 0:
            overlay = f'ov-alpha-{i % 7}'
            verified = True
            skill = f'skill-route-{i % 4}'
            lines.append(
                f'{{"ts":{i},"overlay_id":"{overlay}","verified":{str(verified).lower()},"skill_id":"{skill}"}}'
            )
        elif mod == 1:
            overlay = f'ov-beta-{i % 3}'
            verified = False
            skill = f'skill-exec-{i % 4}'
            lines.append(
                f'{{"ts":{i},"overlay_id":"{overlay}","verified":{str(verified).lower()},"skill_id":"{skill}"}}'
            )
        elif mod == 2:
            lines.append(f'{{"ts":{i},"overlay_id":"","verified":true,"skill_id":"skill-audit"}}')
        elif mod == 3:
            lines.append(f'{{"ts":{i},"skill_id":"skill-noop"}}')
        else:
            lines.append(f'{{"ts":{i},"overlay_id":"ov-gamma","verified":false}}')

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return malformed_count


def _assert_counts_match(actual: dict[str, object], expected: dict[str, object]) -> None:
    for key in (
        "total_rows",
        "valid_rows",
        "malformed_rows",
        "matched_rows",
        "overlay_id_non_empty",
        "verified_true",
    ):
        assert actual[key] == expected[key], f"mismatch on {key}: got {actual[key]}, expected {expected[key]}"


def test_package_structure_and_blood_hygiene() -> None:
    """Verify required package entry points exist and all .blood files obey safety/hygiene rules."""
    assert PKG_DIR.is_dir(), f"Missing package directory: {PKG_DIR}"
    assert (PKG_DIR / "package.blood").is_file(), f"Missing package manifest: {PKG_DIR / 'package.blood'}"
    assert (PKG_DIR / "src" / "main.blood").is_file(), f"Missing entry point: {PKG_DIR / 'src' / 'main.blood'}"
    blood_files = sorted(PKG_DIR.rglob("*.blood"))
    assert blood_files, f"No .blood files found under {PKG_DIR}"
    for file_path in blood_files:
        rel_name = file_path.relative_to(PKG_DIR).as_posix()
        content = file_path.read_text(encoding="utf-8")
        assert "std.Unsafe" not in content, f"Forbidden std.Unsafe in {rel_name}"
        assert not UNSEEDED_COLLECTION_RE.search(content), f"Unseeded Map/Set.new in {rel_name}"
        assert not FORBIDDEN_CAP_RE.search(content), f"Invented cap constant in {rel_name}"


def test_oracle_100k_synthetic_jsonl_parity(tmp_path: Path) -> None:
    """Verify exact count parity between the native binary and Python oracle on 100K rows."""
    binary = _require_binary()
    ledger = tmp_path / "ledger_100k.jsonl"
    malformed_expected = _write_100k_ledger(ledger)

    health = _run_cli(binary, "health")
    assert health["ok"] is True
    assert health["package"] == "ledger_indexer_s0"
    assert health["engine"] == "blood_s0"
    assert health["unsafe_used"] is False
    assert health["crypto_std_used"] is False
    assert health["secure_map_enforced"] is True

    expected = _python_oracle(ledger)
    assert expected["total_rows"] == 100_000
    assert expected["malformed_rows"] == malformed_expected

    actual = _run_cli(binary, "scan", str(ledger))
    assert actual["ok"] is True
    assert actual["engine"] == "blood_s0"
    assert actual["mode"] == "scan"
    _assert_counts_match(actual, expected)


def test_filters_overlay_verified_skill(tmp_path: Path) -> None:
    """Verify overlay_id, verified, skill_id, and combined filters against the oracle."""
    binary = _require_binary()
    ledger = tmp_path / "filters.jsonl"
    rows = [
        {"overlay_id": "ov-alpha-1", "verified": True, "skill_id": "skill-route"},
        {"overlay_id": "ov-alpha-2", "verified": False, "skill_id": "skill-route"},
        {"overlay_id": "ov-beta-1", "verified": True, "skill_id": "skill-exec"},
        {"overlay_id": "", "verified": True, "skill_id": "skill-route"},
        {"verified": False, "skill_id": "skill-noop"},
    ]
    ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    cases: list[tuple[tuple[str, ...], dict[str, object]]] = [
        (("--overlay-id", "alpha"), {"overlay_id": "alpha"}),
        (("--verified", "true"), {"verified": True}),
        (("--verified", "false"), {"verified": False}),
        (("--skill-id", "route"), {"skill_id": "route"}),
        (
            ("--overlay-id", "alpha", "--verified", "true", "--skill-id", "route"),
            {"overlay_id": "alpha", "verified": True, "skill_id": "route"},
        ),
    ]
    for cli_args, oracle_kwargs in cases:
        expected = _python_oracle(ledger, **oracle_kwargs)
        actual = _run_cli(binary, "scan", str(ledger), *cli_args)
        assert actual["ok"] is True
        _assert_counts_match(actual, expected)


def test_tail_reverse_seek_behavior(tmp_path: Path) -> None:
    """Verify reverse-seek tail ordering, oversized N, no trailing newline, and malformed tail lines."""
    binary = _require_binary()
    ledger = tmp_path / "tail.jsonl"
    lines = [
        '{"id":1,"overlay_id":"ov-1","verified":true}',
        '{"id":2,"overlay_id":"ov-2","verified":false}',
        '{"id":3,"overlay_id":"ov-3","verified":true}',
        '{"id":4,"overlay_id":"ov-4"',  # malformed line inside tail window
        '{"id":5,"overlay_id":"ov-5","verified":true}',
        '{"id":6,"overlay_id":"ov-6","verified":false}',
        '{"id":7,"overlay_id":"ov-7","verified":true}',
    ]
    # Intentionally omit trailing newline.
    ledger.write_text("\n".join(lines), encoding="utf-8")

    for tail_n in (5, 1000):
        expected = _python_oracle(ledger, tail=tail_n)
        actual = _run_cli(binary, "scan", str(ledger), "--tail", str(tail_n))
        assert actual["ok"] is True
        assert actual["mode"] == "tail"
        assert actual["tail_requested"] == tail_n
        _assert_counts_match(actual, expected)
        assert actual["tail_lines"] == expected["tail_lines"]


def test_malformed_and_truncated_resilience(tmp_path: Path) -> None:
    """Verify resilience against malformed, truncated, empty, nested, and escaped-quote JSONL lines."""
    binary = _require_binary()
    ledger = tmp_path / "resilience.jsonl"
    lines = [
        "",
        "   \t  ",
        '{"overlay_id":"unclosed',
        '{"overlay_id":"truncated","verified":true',
        "bare text not json",
        '{"overlay_id":"ov-nested","meta":{"a":{"b":[1,2,3]}},"verified":true,"skill_id":"skill-1"}',
        '{"overlay_id":"ov-\\"quoted\\"","verified":true,"skill_id":"skill-\\\\slash"}',
        '{"overlay_id":"ov-valid","verified":false}',
        "",
    ]
    ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

    expected = _python_oracle(ledger)
    assert expected["malformed_rows"] == 3
    assert expected["valid_rows"] == 3

    actual = _run_cli(binary, "scan", str(ledger))
    assert actual["ok"] is True
    _assert_counts_match(actual, expected)


def test_100k_scan_latency_target(tmp_path: Path) -> None:
    """Measure native binary latency on 100K rows and assert < 50.0 ms."""
    binary = _require_binary()
    ledger = tmp_path / "latency_100k.jsonl"
    _write_100k_ledger(ledger)

    # 1 warmup run to fault file pages into cache.
    _run_cli(binary, "scan", str(ledger))

    start = time.perf_counter()
    actual = _run_cli(binary, "scan", str(ledger))
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    print(f"ledger_indexer_s0 100k scan elapsed_ms={elapsed_ms:.2f}")

    assert actual["ok"] is True
    assert elapsed_ms < 50.0, f"100K scan exceeded 50ms target: {elapsed_ms:.2f} ms"
