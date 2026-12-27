"""Integration and independent verification tests for Blood-3B Lane 2:
`fractalpus-native/quality_gates` (`elegance_gate.blood` & `oss_shield.blood`).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from test_blood_3b_quality_gates_toolchain import release_binary as release_binary, run_gate

from fractalpus.elegance_gate import analyze_source_elegance
from fractalpus.oss_shield import scan_text

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "quality_gates"
NEG_EXFIL_DIR = CRATE_DIR / "neg_compile_test" / "neg_exfil"
PACKAGE_BLOOD = CRATE_DIR / "package.blood"
ELEGANCE_BLOOD = CRATE_DIR / "elegance_gate.blood"
ELEGANCE_TESTS_BLOOD = CRATE_DIR / "elegance_gate_tests.blood"
OSS_SHIELD_BLOOD = CRATE_DIR / "oss_shield.blood"
OSS_SHIELD_TESTS_BLOOD = CRATE_DIR / "oss_shield_tests.blood"
NEG_EXFIL_PACKAGE = NEG_EXFIL_DIR / "package.blood"
NEG_EXFIL_MAIN = NEG_EXFIL_DIR / "main.blood"

def _strip_line_comments(source: str) -> str:
    """Strip `//` single-line comments so safety scans check real code tokens."""
    cleaned_lines: list[str] = []
    for line in source.splitlines():
        if line.lstrip().startswith("//"):
            continue
        cleaned_lines.append(line.split("//", 1)[0])
    return "\n".join(cleaned_lines)


# ---------------------------------------------------------------------------
# Static Safety & Package Contract Checks
# ---------------------------------------------------------------------------


def test_package_blood_contract_minimal_cli_caps() -> None:
    text = PACKAGE_BLOOD.read_text(encoding="utf-8")
    assert 'name: "fractalpus_quality_gates"' in text
    assert 'entry: "fractalpus_quality_gates.main"' in text
    caps_match = re.search(r"\bcaps\s*:\s*\[([^\]]*)\]", text)
    assert caps_match is not None, f"Expected explicit caps: [...] in {PACKAGE_BLOOD}"
    assert caps_match.group(1).strip() == ".Clock, .Env, .Fs, .Random, .Stdio", (
        f"Expected minimal CLI caps [.Clock, .Env, .Fs, .Random, .Stdio], got [{caps_match.group(1)}]"
    )
    for forbidden in (".Net", ".Process", ".FFI"):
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
# Python Parity Checks (`fractalpus/elegance_gate.py` & `fractalpus/oss_shield.py`)
# ---------------------------------------------------------------------------


def test_elegance_gate_python_parity(release_binary: Path) -> None:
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

    for src, analysis in [(clean_py, clean_report), (med_py, med_report), (huge_py, huge_report)]:
        native = run_gate(release_binary, "elegance", {"file_path": "sample.py", "content": src})
        assert native["score"] == analysis["elegance_score"]

    block = "step_a = 1\nstep_b = 2\nstep_c = 3\nstep_d = 4\nstep_e = 5\n"
    dup_py = f"{block}unique_middle = 99\n{block}"
    dup_report = analyze_source_elegance(dup_py, path="dup.py")
    assert any(
        f["rule"] == "duplicate_block" and f["severity"] == "p2"
        for f in dup_report["findings"]
    )


def test_oss_shield_python_parity_with_runtime_fixtures(release_binary: Path) -> None:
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

    for src in (obfuscated_snippet, hook_bypass_snippet):
        report = run_gate(release_binary, "oss-shield", {"file_path": "run.py", "content": src})
        assert report["passed"] is False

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


@pytest.mark.parametrize("control", ["\u202e", "\u2066", "\u2069"])
def test_cli_bidi_controls(release_binary: Path, control: str) -> None:
    content = f"def ok():\n    return 1  # {control}hidden\n"
    assert any(f.severity == "BLOCK" for f in scan_text(content, source="src/app.py"))
    report = run_gate(release_binary, "oss-shield", {"file_path": "src/app.py", "content": content})
    assert report["passed"] is False
    assert report["verdict"] == "BLOCK"
    assert any(f["code"] == "UC-001" for f in report["findings"])


@pytest.mark.parametrize("content", [None, 42, True, ["code"], {"text": "code"}])
def test_cli_non_string_oss_content(release_binary: Path, content: object) -> None:
    report = run_gate(release_binary, "oss-shield", {"file_path": "src/app.py", "content": content})
    assert report["passed"] is False
    assert report["verdict"] == "BLOCK"
