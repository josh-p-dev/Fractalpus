"""Tests for GC-1 #9082: Pure-Blood S0 budget & cost rollup verifier crate."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from collections.abc import Generator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
CRATE_DIR = NATIVE_ROOT / "budget_rollup_s0"
WORKSPACE_FILE = NATIVE_ROOT / "workspace.blood"
CLI_PKG_FILE = NATIVE_ROOT / "cli" / "package.blood"
CLI_HEALTH_FILE = NATIVE_ROOT / "cli" / "health.blood"
LOCATOR_SCRIPT = NATIVE_ROOT / "toolchain" / "blood_locator.py"

EXPECTED_CAPS = "[.Env, .Fs, .Stdio]"
_FORBIDDEN_SRC_RE = re.compile(r"\b(?:unsafe|extern)\b|std\.Unsafe")
_MICRO_SCALE = Decimal(1000000)


def _find_blood() -> str | None:
    if not LOCATOR_SCRIPT.is_file():
        return None
    proc = subprocess.run(
        [sys.executable, "-B", str(LOCATOR_SCRIPT), "--tool", "blood"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    path = proc.stdout.strip()
    return path if path and Path(path).is_file() else None


def _strip_line_comments(source: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in source.splitlines())


def _python_rollup_oracle(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Exact Decimal reference rollup matching budget_rollup_s0 semantics."""
    total_cost = Decimal(0)
    total_savings = Decimal(0)
    total_verified = Decimal(0)
    verified_count = 0

    for row in rows:
        cost_raw = row.get("cost_usd", row.get("cost", 0))
        sav_raw = row.get("savings_usd", row.get("savings", 0))
        cost = Decimal(0) if cost_raw is None else Decimal(str(cost_raw))
        sav = Decimal(0) if sav_raw is None else Decimal(str(sav_raw))
        if not cost.is_finite() or cost < 0:
            return {"ok": False, "error_code": "BUDGET_ROW_INVALID"}
        if not sav.is_finite() or sav < 0:
            return {"ok": False, "error_code": "BUDGET_ROW_INVALID"}

        total_cost += cost
        total_savings += sav

        verified = bool(row.get("verified_savings", False))
        provenance = str(row.get("provenance") or "").strip()
        if verified and provenance:
            total_verified += sav
            if sav > 0:
                verified_count += 1

    net_roi = total_verified - total_cost
    return {
        "ok": True,
        "error_code": "",
        "row_count": len(rows),
        "verified_savings_count": verified_count,
        "total_cost_usd": float((total_cost * _MICRO_SCALE).to_integral_value() / _MICRO_SCALE),
        "total_savings_usd": float((total_savings * _MICRO_SCALE).to_integral_value() / _MICRO_SCALE),
        "total_verified_savings_usd": float((total_verified * _MICRO_SCALE).to_integral_value() / _MICRO_SCALE),
        "net_roi_usd": float((net_roi * _MICRO_SCALE).to_integral_value() / _MICRO_SCALE),
    }


def _run_cli(
    binary_path: Path,
    args: list[str],
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary_path), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture(scope="module")
def binary_path(tmp_path_factory: pytest.TempPathFactory) -> Generator[Path, None, None]:
    blood = _find_blood()
    if blood is None:
        pytest.skip("blood toolchain not installed")
    if not (CRATE_DIR / "package.blood").is_file():
        pytest.fail(f"crate manifest missing: {CRATE_DIR / 'package.blood'}")

    build_dir = tmp_path_factory.mktemp("budget_rollup_s0_build")
    iso_db = build_dir / "blood_db"
    exe_name = "budget_rollup_s0.exe" if sys.platform == "win32" else "budget_rollup_s0"
    out_exe = build_dir / exe_name

    preexisting_target = (CRATE_DIR / "target").exists()
    preexisting_blood = (CRATE_DIR / ".blood").exists()
    try:
        proc = subprocess.run(
            [blood, "--db", str(iso_db), "build", "--release", "-o", str(out_exe)],
            cwd=str(CRATE_DIR),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            pytest.fail(
                f"blood build --release failed ({proc.returncode}):\n"
                f"stdout={proc.stdout}\n"
                f"stderr={proc.stderr}"
            )
        if not out_exe.is_file():
            pytest.fail(f"blood build --release succeeded but output binary missing: {out_exe}")
        yield out_exe
    finally:
        if not preexisting_target:
            shutil.rmtree(CRATE_DIR / "target", ignore_errors=True)
        if not preexisting_blood:
            shutil.rmtree(CRATE_DIR / ".blood", ignore_errors=True)
        shutil.rmtree(build_dir, ignore_errors=True)


def test_crate_structure_manifest_and_registration() -> None:
    assert (CRATE_DIR / ".gitignore").is_file(), f"missing crate .gitignore under {CRATE_DIR}"
    assert (CRATE_DIR / "package.blood").is_file(), f"missing crate manifest under {CRATE_DIR}"
    blood_files = sorted(CRATE_DIR.rglob("*.blood"))
    assert blood_files, f"expected .blood files under {CRATE_DIR}"
    blood_relpaths = {p.relative_to(CRATE_DIR).as_posix() for p in blood_files}
    assert "src/main.blood" in blood_relpaths
    assert "src/rollup.blood" in blood_relpaths
    assert any(rel.startswith("tests/") and rel.endswith(".blood") for rel in blood_relpaths)

    manifest = (CRATE_DIR / "package.blood").read_text(encoding="utf-8")
    assert 'name: "budget_rollup_s0"' in manifest
    assert 'version: "0.1.0"' in manifest
    assert 'entry: "budget_rollup_s0.main"' in manifest
    assert f"caps: {EXPECTED_CAPS}" in manifest

    src_files = sorted((CRATE_DIR / "src").glob("*.blood"))
    assert src_files, "expected Blood source files under src/"
    for src_file in src_files:
        code = _strip_line_comments(src_file.read_text(encoding="utf-8"))
        match = _FORBIDDEN_SRC_RE.search(code)
        assert match is None, f"forbidden token {match.group(0)!r} in {src_file.name}"

    ws_text = WORKSPACE_FILE.read_text(encoding="utf-8")
    assert ws_text.count('"budget_rollup_s0"') == 1

    cli_pkg_text = CLI_PKG_FILE.read_text(encoding="utf-8")
    dep_lines = [line for line in cli_pkg_text.splitlines() if 'name: "budget_rollup_s0"' in line]
    assert len(dep_lines) == 1
    assert 'path: "../budget_rollup_s0"' in dep_lines[0]
    assert f"caps: {EXPECTED_CAPS}" in dep_lines[0]

    cli_health_text = CLI_HEALTH_FILE.read_text(encoding="utf-8")
    assert cli_health_text.count('"budget_rollup_s0"') == 1


def test_blood_test_suite_passes(tmp_path: Path) -> None:
    blood = _find_blood()
    if blood is None:
        pytest.skip("blood toolchain not installed")
    iso_db = tmp_path / "blood_test_db"
    proc = subprocess.run(
        [blood, "--db", str(iso_db), "test", "budget_rollup_s0"],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"blood test failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"


def test_version_self_test_and_cli_usage(binary_path: Path) -> None:
    for flag in ("--version", "-V", "version"):
        ver = _run_cli(binary_path, [flag])
        assert ver.returncode == 0, f"{flag} failed: {ver.stderr}"
        assert ver.stdout.strip() == "budget_rollup_s0 0.1.0"

    st = _run_cli(binary_path, ["self-test"])
    assert st.returncode == 0, f"self-test failed: {st.stderr}"
    payload = json.loads(st.stdout)
    assert payload["ok"] is True
    assert payload["crate"] == "budget_rollup_s0"
    assert payload["version"] == "0.1.0"
    assert payload["checks_passed"] >= 5

    for bad_args in ([], ["unknown-cmd"], ["eval"]):
        bad = _run_cli(binary_path, bad_args)
        assert bad.returncode == 2, f"expected exit 2 for {bad_args}, got {bad.returncode}"


@pytest.mark.parametrize(
    ("case_name", "rows"),
    [
        (
            "exact_decimal_no_float_drift",
            [
                {
                    "row_id": "r1",
                    "cost_usd": 0.1,
                    "savings_usd": 10.0,
                    "verified_savings": True,
                    "provenance": "receipt:1",
                },
                {
                    "row_id": "r2",
                    "cost_usd": 0.2,
                    "savings_usd": 5.5,
                    "verified_savings": True,
                    "provenance": "   ",
                },
                {
                    "row_id": "r3",
                    "cost": 1.25,
                    "savings": 3.0,
                    "verified_savings": False,
                    "provenance": "receipt:2",
                },
            ],
        ),
        (
            "negative_net_roi_with_string_amounts",
            [
                {
                    "row_id": "a1",
                    "cost_usd": "4.750001",
                    "savings_usd": "1.25",
                    "verified_savings": True,
                    "provenance": "ledger:42",
                },
                {
                    "row_id": "a2",
                    "cost": "0.249999",
                    "savings": "0",
                    "verified_savings": True,
                    "provenance": "ledger:43",
                },
            ],
        ),
        (
            "empty_rows",
            [],
        ),
    ],
)
def test_rollup_arithmetic_parity_with_python_oracle(
    binary_path: Path,
    case_name: str,
    rows: list[dict[str, Any]],
) -> None:
    expected = _python_rollup_oracle(rows)
    assert expected["ok"] is True
    proc = _run_cli(binary_path, ["eval-json"], stdin_text=json.dumps({"rows": rows}))
    assert proc.returncode == 0, f"{case_name} failed: stdout={proc.stdout} stderr={proc.stderr}"
    resp = json.loads(proc.stdout)
    assert resp["ok"] is True
    assert resp["error_code"] == ""
    assert resp["row_count"] == expected["row_count"]
    assert resp["verified_savings_count"] == expected["verified_savings_count"]
    assert resp["total_cost_usd"] == expected["total_cost_usd"]
    assert resp["total_savings_usd"] == expected["total_savings_usd"]
    assert resp["total_verified_savings_usd"] == expected["total_verified_savings_usd"]
    assert resp["net_roi_usd"] == expected["net_roi_usd"]


@pytest.mark.parametrize(
    ("case_name", "raw_json"),
    [
        ("neg_cost_cent", '{"rows":[{"row_id":"c1","cost_usd":-0.01,"savings_usd":10.0}]}'),
        ("neg_cost_int", '{"rows":[{"row_id":"c2","cost":-1}]}'),
        ("neg_cost_sci", '{"rows":[{"row_id":"c3","cost_usd":-1e-6}]}'),
        ("neg_cost_str", '{"rows":[{"row_id":"c4","cost_usd":"-0.01"}]}'),
        ("neg_savings_cent", '{"rows":[{"row_id":"s1","cost_usd":1.0,"savings_usd":-0.01}]}'),
        ("neg_savings_int", '{"rows":[{"row_id":"s2","savings":-1}]}'),
        ("neg_savings_sci", '{"rows":[{"row_id":"s3","savings_usd":-1e-6}]}'),
        ("neg_savings_str", '{"rows":[{"row_id":"s4","savings_usd":"-1.50"}]}'),
        ("nan_bare", '{"rows":[{"row_id":"n1","cost_usd":NaN}]}'),
        ("nan_str", '{"rows":[{"row_id":"n2","cost_usd":"NaN"}]}'),
        ("nan_lower_str", '{"rows":[{"row_id":"n3","savings_usd":"nan"}]}'),
        ("inf_bare", '{"rows":[{"row_id":"i1","cost_usd":Infinity}]}'),
        ("inf_str", '{"rows":[{"row_id":"i2","cost_usd":"Infinity"}]}'),
        ("ninf_bare", '{"rows":[{"row_id":"i3","savings_usd":-Infinity}]}'),
        ("ninf_str", '{"rows":[{"row_id":"i4","cost_usd":"-Infinity"}]}'),
        ("inf_short_str", '{"rows":[{"row_id":"i5","cost_usd":"inf"}]}'),
        ("ninf_short_str", '{"rows":[{"row_id":"i6","savings_usd":"-inf"}]}'),
    ],
)
def test_adversarial_fail_closed_budget_row_invalid(
    binary_path: Path,
    case_name: str,
    raw_json: str,
) -> None:
    proc = _run_cli(binary_path, ["eval-json"], stdin_text=raw_json)
    assert proc.returncode == 1, f"{case_name}: expected exit 1, got {proc.returncode}: {proc.stdout}"
    resp = json.loads(proc.stdout)
    assert resp["ok"] is False
    assert resp["error_code"] == "BUDGET_ROW_INVALID"
    assert resp["row_count"] == 0
    assert resp["total_cost_usd"] == 0
    assert resp["net_roi_usd"] == 0


def test_malformed_input_and_eval_file(binary_path: Path, tmp_path: Path) -> None:
    for label, raw in (
        ("empty", ""),
        ("invalid_json", "{bad"),
        ("missing_rows", "{}"),
        ("trailing_tokens", '{"rows":[]} junk'),
    ):
        proc = _run_cli(binary_path, ["eval-json"], stdin_text=raw)
        assert proc.returncode == 1, f"{label}: expected exit 1, got {proc.returncode}"
        resp = json.loads(proc.stdout)
        assert resp["ok"] is False
        assert resp["error_code"] == "MALFORMED_INPUT"

    valid_file = tmp_path / "valid_rollup.json"
    valid_file.write_text(
        json.dumps(
            {
                "rows": [
                    {
                        "row_id": "f1",
                        "cost_usd": 2.5,
                        "savings_usd": 7.5,
                        "verified_savings": True,
                        "provenance": "invoice:99",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    ok_proc = _run_cli(binary_path, ["eval", str(valid_file)])
    assert ok_proc.returncode == 0
    ok_resp = json.loads(ok_proc.stdout)
    assert ok_resp["ok"] is True
    assert ok_resp["net_roi_usd"] == 5.0

    missing_proc = _run_cli(binary_path, ["eval", str(tmp_path / "nonexistent.json")])
    assert missing_proc.returncode == 1
    missing_resp = json.loads(missing_proc.stdout)
    assert missing_resp["ok"] is False
    assert missing_resp["error_code"] == "MALFORMED_INPUT"
