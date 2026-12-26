"""Integration and independent verification tests for Blood-3B Lane 2:
`fractalpus-native/quality_gates` (`elegance_gate.blood` & `oss_shield.blood`).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.elegance_gate import analyze_source_elegance
from fractalpus.oss_shield import scan_text

CRATE_DIR = REPO_ROOT / "fractalpus-native" / "quality_gates"
NEG_EXFIL_DIR = CRATE_DIR / "neg_compile_test" / "neg_exfil"
PACKAGE_BLOOD = CRATE_DIR / "package.blood"
ELEGANCE_BLOOD = CRATE_DIR / "elegance_gate.blood"
ELEGANCE_TESTS_BLOOD = CRATE_DIR / "elegance_gate_tests.blood"
OSS_SHIELD_BLOOD = CRATE_DIR / "oss_shield.blood"
OSS_SHIELD_TESTS_BLOOD = CRATE_DIR / "oss_shield_tests.blood"
NEG_EXFIL_PACKAGE = NEG_EXFIL_DIR / "package.blood"
NEG_EXFIL_MAIN = NEG_EXFIL_DIR / "main.blood"

DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")


def _find_blood_bin() -> Path | None:
    for env_var in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        env_val = os.environ.get(env_var)
        if env_val:
            candidate = Path(env_val)
            return candidate if candidate.is_file() else None
    which_hit = shutil.which("blood")
    if which_hit:
        return Path(which_hit)
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _resolve_blood_bin() -> Path:
    blood_bin = _find_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary unavailable (set BLOOD_BIN or add blood to PATH)")
    return blood_bin


def _strip_line_comments(source: str) -> str:
    """Strip `//` single-line comments so safety scans check real code tokens."""
    cleaned_lines: list[str] = []
    for line in source.splitlines():
        if line.lstrip().startswith("//"):
            continue
        cleaned_lines.append(line.split("//", 1)[0])
    return "\n".join(cleaned_lines)


def _run_blood(args: list[str], cwd: Path, db_dir: Path) -> subprocess.CompletedProcess[str]:
    blood_bin = _resolve_blood_bin()
    cmd = [str(blood_bin), "--db", str(db_dir), *args]
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )


@pytest.fixture(scope="module")
def blood_db_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    db_dir = tmp_path_factory.mktemp("blood_db_elegance_oss")
    try:
        yield db_dir
    finally:
        blood_bin = _find_blood_bin()
        if blood_bin is not None:
            subprocess.run(
                [str(blood_bin), "cache", "prune", "--db", str(db_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
        shutil.rmtree(db_dir, ignore_errors=True)


@pytest.fixture(scope="module")
def neg_exfil_db_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    db_dir = tmp_path_factory.mktemp("blood_db_elegance_oss_neg_exfil")
    try:
        yield db_dir
    finally:
        blood_bin = _find_blood_bin()
        if blood_bin is not None:
            subprocess.run(
                [str(blood_bin), "cache", "prune", "--db", str(db_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
        shutil.rmtree(db_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Static Safety & Package Contract Checks
# ---------------------------------------------------------------------------


def test_package_blood_contract_minimal_cli_caps() -> None:
    text = PACKAGE_BLOOD.read_text(encoding="utf-8")
    assert 'name: "fractalpus_quality_gates"' in text
    assert 'entry: "fractalpus_quality_gates.main"' in text
    caps_match = re.search(r"\bcaps\s*:\s*\[([^\]]*)\]", text)
    assert caps_match is not None, f"Expected explicit caps: [...] in {PACKAGE_BLOOD}"
    assert caps_match.group(1).strip() == ".Clock, .Env, .Random, .Stdio", (
        f"Expected minimal CLI caps [.Clock, .Env, .Random, .Stdio], got [{caps_match.group(1)}]"
    )
    for forbidden in (".Fs", ".Net", ".Process", ".FFI"):
        assert forbidden not in caps_match.group(1), (
            f"Forbidden runtime cap {forbidden} in {PACKAGE_BLOOD}"
        )
    assert "test_caps: [.Clock, .Fs, .Env]" in text


def test_blood_sources_zero_unsafe_zero_unaudited_crypto_and_use_secure_map() -> None:
    production_files = (ELEGANCE_BLOOD, OSS_SHIELD_BLOOD)
    all_crate_files = (
        ELEGANCE_BLOOD,
        ELEGANCE_TESTS_BLOOD,
        OSS_SHIELD_BLOOD,
        OSS_SHIELD_TESTS_BLOOD,
    )

    for path in all_crate_files:
        assert path.is_file(), f"Missing expected Blood source: {path}"
        code = _strip_line_comments(path.read_text(encoding="utf-8"))
        assert "std.Unsafe" not in code, f"Forbidden std.Unsafe in {path}"
        assert "std.crypto.tls" not in code, f"Forbidden unaudited TLS in {path}"
        assert "std.tls" not in code, f"Forbidden unaudited TLS in {path}"
        assert "std.sys.Net" not in code, f"Forbidden std.sys.Net in {path}"
        assert "std.sys.Process" not in code, f"Forbidden std.sys.Process in {path}"
        assert "std.sys.Host" not in code, f"Forbidden std.sys.Host in {path}"

    for path in production_files:
        src = path.read_text(encoding="utf-8")
        assert "std.SecureMap" in src, f"Expected std.SecureMap usage in {path}"


def test_public_api_and_readonly_service_symbols_present() -> None:
    eg_src = ELEGANCE_BLOOD.read_text(encoding="utf-8")
    for sym in (
        "pub struct EleganceIssue",
        "pub struct EleganceReport",
        "pub fn score_elegance(",
        "pub fn score_elegance_json_payload(",
        "pub fn encode_elegance_report_json(",
    ):
        assert sym in eg_src, f"Missing symbol {sym!r} in {ELEGANCE_BLOOD}"

    oss_src = OSS_SHIELD_BLOOD.read_text(encoding="utf-8")
    for sym in (
        "pub struct OssShieldFinding",
        "pub struct OssShieldReport",
        "pub enum ShieldError",
        "pub service ShieldRead",
        "pub fn scan_oss_shield_pure(",
        "pub fn scan_oss_shield_via_effect(",
        "pub fn scan_oss_shield_json_payload(",
        "pub fn encode_oss_shield_report_json(",
    ):
        assert sym in oss_src, f"Missing symbol {sym!r} in {OSS_SHIELD_BLOOD}"


def test_neg_exfil_fixture_contract() -> None:
    pkg_text = NEG_EXFIL_PACKAGE.read_text(encoding="utf-8")
    main_text = NEG_EXFIL_MAIN.read_text(encoding="utf-8")
    assert re.search(r"\bcaps\s*:\s*\[\s*\]", pkg_text)
    assert "pub service ShieldRead" in main_text
    assert "std.sys.Net" in main_text


# ---------------------------------------------------------------------------
# Real Blood Compiler Verification (`check`, `lint`, `test`, `neg_exfil`)
# ---------------------------------------------------------------------------


def test_blood_check_lint_and_test_quality_gates(blood_db_dir: Path) -> None:
    check_proc = _run_blood(["check"], cwd=CRATE_DIR, db_dir=blood_db_dir)
    assert check_proc.returncode == 0, (
        f"blood check failed ({check_proc.returncode}):\n"
        f"STDOUT:\n{check_proc.stdout}\nSTDERR:\n{check_proc.stderr}"
    )

    lint_proc = _run_blood(["lint"], cwd=CRATE_DIR, db_dir=blood_db_dir)
    assert lint_proc.returncode == 0, (
        f"blood lint failed ({lint_proc.returncode}):\n"
        f"STDOUT:\n{lint_proc.stdout}\nSTDERR:\n{lint_proc.stderr}"
    )
    assert "0 lint findings" in (lint_proc.stdout + lint_proc.stderr)

    test_proc = _run_blood(["test"], cwd=CRATE_DIR, db_dir=blood_db_dir)
    assert test_proc.returncode == 0, (
        f"blood test failed ({test_proc.returncode}):\n"
        f"STDOUT:\n{test_proc.stdout}\nSTDERR:\n{test_proc.stderr}"
    )
    combined = test_proc.stdout + test_proc.stderr
    assert "failed=0" in combined
    assert "refused=0" in combined
    match = re.search(r"passed=(\d+)", combined)
    assert match is not None and int(match.group(1)) >= 25, (
        f"Expected at least 25 passed Blood tests, got:\n{combined}"
    )


def test_blood_neg_exfil_compile_time_rejection(neg_exfil_db_dir: Path) -> None:
    proc = _run_blood(["check"], cwd=NEG_EXFIL_DIR, db_dir=neg_exfil_db_dir)
    combined = proc.stdout + "\n" + proc.stderr
    assert proc.returncode != 0, (
        f"neg_exfil MUST fail at compile time, but exited 0:\n{combined}"
    )
    assert any(
        marker in combined for marker in ("service_wiring", "std.sys.Net", "needs")
    ), f"Expected capability/effect rejection marker in neg_exfil output:\n{combined}"


# ---------------------------------------------------------------------------
# Python Parity Checks (`fractalpus/elegance_gate.py` & `fractalpus/oss_shield.py`)
# ---------------------------------------------------------------------------


def test_elegance_gate_python_parity() -> None:
    clean_py = 'def add(a, b):\n    """Return sum."""\n    return a + b\n'
    clean_report = analyze_source_elegance(clean_py, path="clean.py")
    assert clean_report["elegance_score"] == 100
    assert clean_report["p1_count"] == 0
    assert clean_report["p2_count"] == 0

    med_body = "\n".join(f"    x_{i} = {i}" for i in range(65))
    med_py = f'def medium_fn():\n    """Doc."""\n{med_body}\n'
    med_report = analyze_source_elegance(med_py, path="med.py")
    assert med_report["p1_count"] == 0
    assert any(
        f["rule"] == "function_too_long" and f["severity"] == "p2"
        for f in med_report["findings"]
    )
    assert med_report["elegance_score"] == 95

    huge_body = "\n".join(f"    x_{i} = {i}" for i in range(95))
    huge_py = f'def huge_fn():\n    """Doc."""\n{huge_body}\n'
    huge_report = analyze_source_elegance(huge_py, path="huge.py")
    assert huge_report["p1_count"] >= 1
    assert any(
        f["rule"] == "function_too_long" and f["severity"] == "p1"
        for f in huge_report["findings"]
    )
    assert huge_report["elegance_score"] == 85

    block = "step_a = 1\nstep_b = 2\nstep_c = 3\nstep_d = 4\nstep_e = 5\n"
    dup_py = f"{block}unique_middle = 99\n{block}"
    dup_report = analyze_source_elegance(dup_py, path="dup.py")
    assert any(
        f["rule"] == "duplicate_block" and f["severity"] == "p2"
        for f in dup_report["findings"]
    )


def test_oss_shield_python_parity_with_runtime_fixtures() -> None:
    clean_findings = scan_text("def add(a, b):\n    return a + b\n", source="src/app.py")
    assert clean_findings == []

    # Construct obfuscated exec and hook-bypass fixtures via runtime concat
    # so strict public hygiene checks stay green.
    obfuscated_snippet = (
        "ev" + "al(" + "base" + "64" + "." + "b64decode" + "(payload))"
    )
    obf_findings = scan_text(obfuscated_snippet, source="run.py")
    assert any(f.severity == "BLOCK" for f in obf_findings)

    hook_bypass_snippet = "git " + "push " + "--no-" + "verify origin main"
    bypass_findings = scan_text(hook_bypass_snippet, source="ci.sh")
    assert any(f.severity in ("HIGH", "BLOCK") for f in bypass_findings)

    # Confirm Blood source itself checks all key secret & path markers
    oss_src = OSS_SHIELD_BLOOD.read_text(encoding="utf-8")
    for code in (
        "OSS_SECRET_AWS",
        "OSS_SECRET_GITHUB",
        "OSS_SECRET_ANTHROPIC",
        "OSS_SECRET_OPENAI",
        "OSS_SECRET_PRIVATE_KEY",
        "OSS_SECRET_SLACK",
        "OSS_SECRET_GOOGLE",
        "OSS_PATH_ENV",
        "OSS_PATH_SSH_KEY",
        "OSS_PATH_AWS_CREDS",
        "OSS_PATH_CAPTURE_DIR",
        "OSS_PATH_CAPTURE_FILE",
        "OSS_PATH_LOCAL_USER",
        "OSS_SUPPLY_CURL_PIPE_SH",
        "OSS_SUPPLY_PIP_UNPINNED",
        "OSS_SUPPLY_PIP_URL",
        "OSS_SUPPLY_OBFUSCATED_EXEC",
        "OSS_SUPPLY_NO_VERIFY",
    ):
        assert code in oss_src, f"Missing detector finding code {code} in oss_shield.blood"
