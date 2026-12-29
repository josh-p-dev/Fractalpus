"""Behavioral tests for Chaos Gauntlet live-guard gaps (#2137 & #2138).

Directly executes:
- ``scripts.anti_theater_guard._check_diff_ssot_shadows`` / ``scan_diff`` for
  duplicated TypeSafe 2027 hosted Jev pricing constants outside
  ``fractalpus/budget/ledger.py`` (#2137).
- ``scripts.check_public_hygiene.check_media_privacy_gate`` for
  ``*.cul-capture.png``, ``*.cul-capture.mp4``, and generic ``.cul-capture.*``
  capture filenames (#2138).
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script(module_name: str, rel_path: str) -> Any:
    if module_name in sys.modules:
        return sys.modules[module_name]
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


anti_theater_guard = _load_script("_chaos_anti_theater_guard", "scripts/anti_theater_guard.py")
check_public_hygiene = _load_script("_chaos_check_public_hygiene", "scripts/check_public_hygiene.py")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_pricing_shadow_blocked_outside_ledger_ssot() -> None:
    """Duplicated TYPESAFE_STD_2027_* pricing assignments outside ledger.py are blocked."""
    added_lines = {
        12: "TYPESAFE_STD_2027_INPUT_USD_PER_1M = 0.042",
        13: "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M: float = 0.15",
    }
    findings = anti_theater_guard._check_diff_ssot_shadows(
        "scripts/some_billing_helper.py",
        added_lines,
    )
    assert len(findings) == 2
    for finding in findings:
        assert finding["rule"] == "ssot_shadow_literal"
        assert (
            "Import from fractalpus.budget.ledger instead of duplicating SSOT pricing literals"
            in finding["remediation"]
        )


def test_pricing_shadow_allows_ledger_ssot_and_imports_and_tests() -> None:
    """Canonical SSOT, legitimate imports, comparisons, and test files are not false-flagged."""
    ledger_findings = anti_theater_guard._check_diff_ssot_shadows(
        "fractalpus/budget/ledger.py",
        {
            25: "TYPESAFE_STD_2027_INPUT_USD_PER_1M: float = 0.042",
            26: "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M: float = 0.0",
        },
    )
    assert ledger_findings == []

    import_findings = anti_theater_guard._check_diff_ssot_shadows(
        "scripts/some_billing_helper.py",
        {
            5: "from fractalpus.budget.ledger import TYPESAFE_STD_2027_INPUT_USD_PER_1M",
            6: "if rate == TYPESAFE_STD_2027_INPUT_USD_PER_1M:",
            7: "    pass",
            8: "# TYPESAFE_STD_2027_OUTPUT_USD_PER_1M = 0.15",
        },
    )
    assert import_findings == []

    test_findings = anti_theater_guard._check_diff_ssot_shadows(
        "tests/fixtures/sample_pricing.py",
        {1: "TYPESAFE_STD_2027_INPUT_USD_PER_1M = 0.042"},
    )
    assert test_findings == []


def test_scan_diff_blocks_pricing_shadow_in_temp_repo(tmp_path: Path) -> None:
    """End-to-end scan_diff on a synthetic git repo catches duplicated pricing constant."""
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "ci@example.com")
    _git(tmp_path, "config", "user.name", "CI")

    target = tmp_path / "fractalpus" / "helper.py"
    target.parent.mkdir(parents=True)
    target.write_text("VALUE = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")

    target.write_text(
        "VALUE = 1\nTYPESAFE_STD_2027_INPUT_USD_PER_1M = 0.042\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "shadow pricing")

    report = anti_theater_guard.scan_diff(tmp_path, "HEAD~1")
    assert report["skipped"] is False
    assert any(
        f["rule"] == "ssot_shadow_literal"
        and f["file"] == "fractalpus/helper.py"
        and "Import from fractalpus.budget.ledger instead of duplicating SSOT pricing literals"
        in f.get("remediation", "")
        for f in report["findings"]
    )


def test_cul_capture_filenames_blocked_by_privacy_gate(tmp_path: Path) -> None:
    """foo.cul-capture.png, bar.cul-capture.mp4, and generic .cul-capture.* are blocked."""
    findings = check_public_hygiene.check_media_privacy_gate(
        tmp_path,
        discovered_files=[
            "foo.cul-capture.png",
            "bar.cul-capture.mp4",
            "nested/session.CUL-CAPTURE.webp",
            "docs/ghost-hands-capture-overview.md",
        ],
    )
    flagged_paths = {f["path"] for f in findings if f["rule"] == "forbidden_capture_filename"}
    assert "foo.cul-capture.png" in flagged_paths
    assert "bar.cul-capture.mp4" in flagged_paths
    assert "nested/session.CUL-CAPTURE.webp" in flagged_paths
    assert "docs/ghost-hands-capture-overview.md" not in flagged_paths


def test_cul_capture_fixture_path_remains_exempt(tmp_path: Path) -> None:
    """Explicit test fixtures under tests/fixtures/** stay exempt."""
    findings = check_public_hygiene.check_media_privacy_gate(
        tmp_path,
        discovered_files=["tests/fixtures/sample.cul-capture.png"],
    )
    assert [f for f in findings if f["rule"] == "forbidden_capture_filename"] == []


def test_doc_missing_cli_command_warning_vs_strict(tmp_path: Path, monkeypatch: Any) -> None:
    """Additive doc_missing_cli_command warns in default mode and fails closed in strict/tag mode."""
    monkeypatch.delenv("GITHUB_REF_TYPE", raising=False)
    monkeypatch.delenv("FRACTALPUS_STRICT_DOC_PARITY", raising=False)

    assert check_public_hygiene._is_strict_doc_parity(False) is False
    assert check_public_hygiene._is_strict_doc_parity(True) is True

    monkeypatch.setenv("GITHUB_REF_TYPE", "tag")
    assert check_public_hygiene._is_strict_doc_parity(False) is True
    monkeypatch.delenv("GITHUB_REF_TYPE", raising=False)

    monkeypatch.setenv("FRACTALPUS_STRICT_DOC_PARITY", "1")
    assert check_public_hygiene._is_strict_doc_parity(False) is True
    monkeypatch.delenv("FRACTALPUS_STRICT_DOC_PARITY", raising=False)

    # Warning finding is excluded from --only-violations formatting.
    warn_report = {
        "ok": True,
        "findings": [
            {
                "kind": "doc_sync",
                "rule": "doc_missing_cli_command",
                "path": "README.md",
                "line": None,
                "column": None,
                "match": None,
                "severity": "warning",
                "message": "README.md is missing CLI subcommand 'fractalpus newcmd'.",
            }
        ],
    }
    assert check_public_hygiene._format_only_violations_report(warn_report) == ""

    err_report = {
        "ok": False,
        "findings": [
            {
                "kind": "doc_sync",
                "rule": "doc_missing_cli_command",
                "path": "README.md",
                "line": None,
                "column": None,
                "match": None,
                "message": "README.md is missing CLI subcommand 'fractalpus newcmd'.",
            }
        ],
    }
    assert "doc_missing_cli_command" in check_public_hygiene._format_only_violations_report(err_report)


def test_doc_missing_cli_command_scoped_to_cli_index_docs(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """doc_missing_cli_command is enforced on llms.txt and docs/AGENT-SETUP.md, not README.md."""
    (tmp_path / "pcp" / "roles").mkdir(parents=True)
    (tmp_path / "pcp" / "roles" / "builder.md").write_text("# builder\n", encoding="utf-8")
    (tmp_path / "pcp" / "levels").mkdir(parents=True)
    (tmp_path / "pcp" / "levels" / "L0.md").write_text("# L0\n", encoding="utf-8")
    (tmp_path / "skills" / "demo-skill").mkdir(parents=True)
    (tmp_path / "skills" / "demo-skill" / "SKILL.md").write_text("# demo-skill\n", encoding="utf-8")
    (tmp_path / "docs").mkdir(parents=True)

    # README.md intentionally omits 'fractalpus nozzle' (curated landing page),
    # while keeping version, role, and skill parity.
    (tmp_path / "README.md").write_text(
        "v5.4.3\nbuilder\ndemo-skill\nfractalpus status\n",
        encoding="utf-8",
    )
    # llms.txt and docs/AGENT-SETUP.md are CLI-index docs and omit 'fractalpus nozzle'.
    (tmp_path / "llms.txt").write_text(
        "v5.4.3\nbuilder\ndemo-skill\nfractalpus status\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "AGENT-SETUP.md").write_text(
        "v5.4.3\nbuilder\ndemo-skill\nfractalpus status\n",
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text("## [5.4.3]\n", encoding="utf-8")

    monkeypatch.setattr(
        check_public_hygiene,
        "_discover_cli_subcommands",
        lambda _root: (["status", "nozzle"], None),
    )

    _summary, findings = check_public_hygiene._evaluate_doc_sync(
        tmp_path,
        version="5.4.3",
        strict_doc_parity=True,
    )

    cli_missing = [f for f in findings if f["rule"] == "doc_missing_cli_command"]
    flagged_paths = {f["path"] for f in cli_missing}
    assert flagged_paths == {"llms.txt", "docs/AGENT-SETUP.md"}
    assert "README.md" not in flagged_paths
    assert all(f.get("severity", "error") == "error" for f in cli_missing)

    # Verify version/role/skill parity on README.md is still enforced.
    (tmp_path / "README.md").write_text("curated landing page\n", encoding="utf-8")
    _summary2, findings2 = check_public_hygiene._evaluate_doc_sync(
        tmp_path,
        version="5.4.3",
        strict_doc_parity=True,
    )
    readme_rules = {f["rule"] for f in findings2 if f["path"] == "README.md"}
    assert "doc_missing_cli_command" not in readme_rules
    assert {"doc_missing_version", "doc_missing_pcp_role", "doc_missing_skill"} <= readme_rules

