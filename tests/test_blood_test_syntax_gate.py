"""Behavioral tests for non-canonical Blood test syntax detection in blood_pre_pr_gate."""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.blood_pre_pr_gate import main as gate_main
from scripts.blood_pre_pr_gate import run_blood_pre_pr_gate


def test_canonical_blood_at_test_and_native_test_pass(tmp_path: Path) -> None:
    src = (
        '@test\n'
        'fn check_addition() {\n'
        '    assert_eq(2 + 2, 4);\n'
        '}\n\n'
        'test "native blood test" {\n'
        '    assert_eq(3 * 3, 9);\n'
        '}\n'
    )
    f = tmp_path / "tests" / "canonical_test.blood"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(src, encoding="utf-8")

    report = run_blood_pre_pr_gate(tmp_path, files=["tests/canonical_test.blood"], run_blood_lint=False)
    assert report["ok"] is True
    assert report["decision"] == "allow"
    assert report["findings"] == []


def test_rust_test_attribute_blocked_with_exact_line_and_remediation(tmp_path: Path) -> None:
    src = (
        "// Leading comment\n"
        "#[test]\n"
        "fn accidental_rust_test() {\n"
        "    assert_eq(1 + 1, 2);\n"
        "}\n"
    )
    f = tmp_path / "tests" / "rust_attr.blood"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(src, encoding="utf-8")

    report = run_blood_pre_pr_gate(tmp_path, files=["tests/rust_attr.blood"], run_blood_lint=False)
    assert report["ok"] is False
    assert report["decision"] == "block"
    findings = [item for item in report["findings"] if item["rule_id"] == "non_canonical_blood_test_syntax"]
    assert len(findings) == 1
    assert findings[0]["file"] == "tests/rust_attr.blood"
    assert findings[0]["line"] == 2
    assert "#[test]" in findings[0]["message"]
    assert "@test" in findings[0]["remediation"]


def test_non_canonical_pub_fn_test_u8_blocked_with_exact_line(tmp_path: Path) -> None:
    src = (
        "fn helper() -> u8 {\n"
        "    return 0;\n"
        "}\n"
        "pub fn test_smoke_check() -> u8 {\n"
        "    assert_eq(helper(), 0);\n"
        "    return 0;\n"
        "}\n"
    )
    f = tmp_path / "tests" / "legacy_u8.blood"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(src, encoding="utf-8")

    report = run_blood_pre_pr_gate(tmp_path, files=["tests/legacy_u8.blood"], run_blood_lint=False)
    assert report["ok"] is False
    findings = [item for item in report["findings"] if item["rule_id"] == "non_canonical_blood_test_syntax"]
    assert len(findings) == 1
    assert findings[0]["file"] == "tests/legacy_u8.blood"
    assert findings[0]["line"] == 4
    assert "pub fn test_*() -> u8" in findings[0]["message"]
    assert "@test" in findings[0]["remediation"]


def test_cli_exit_code_and_json_report(tmp_path: Path, capsys) -> None:
    f = tmp_path / "tests" / "bad_syntax.blood"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(
        '#[test]\n'
        'fn one() { assert_eq(2, 2); }\n'
        '// comment mentioning #[test] and pub fn test_ignored() -> u8\n'
        'let msg = "string mentioning #[test] and pub fn test_str() -> u8";\n',
        encoding="utf-8",
    )

    rc = gate_main([
        "--repo-root",
        str(tmp_path),
        "--files",
        "tests/bad_syntax.blood",
        "--no-blood-lint",
        "--json",
    ])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["decision"] == "block"
    syntax_findings = [
        item for item in payload["findings"] if item["rule_id"] == "non_canonical_blood_test_syntax"
    ]
    assert len(syntax_findings) == 1
    assert syntax_findings[0]["line"] == 1
