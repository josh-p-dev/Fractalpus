"""Behavioral acceptance tests for DI-2 CBOM scanner and PQC crypto hygiene gate."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import cbom_cmd, get_command_spec
from fractalpus.security.cbom_scanner import (
    SCHEMA_VERSION,
    STATUS_CNSA2_APPROVED,
    STATUS_DEPRECATED_BLOCKED,
    STATUS_TRANSITIONAL,
    SUPPORTED_EXTENSIONS,
    format_blocked_findings,
    has_blocked_findings,
    scan_file,
    scan_repository,
    write_cbom_json,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "check_pqc_crypto_hygiene.py"

EXPECTED_REPORT_KEYS = {"schema_version", "tool", "findings", "summary"}
EXPECTED_FINDING_KEYS = {"file", "line", "language", "primitive", "category", "status"}
EXPECTED_SUMMARY_KEYS = {
    "total",
    "cnsa2_approved",
    "transitional",
    "deprecated_blocked",
    "files_scanned",
    "by_language",
    "by_category",
}


def _run_gate(
    *args: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _write_fixture(repo_root: Path, rel_path: str, content: str) -> Path:
    target = repo_root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _assert_report_schema(report: dict[str, Any]) -> None:
    assert EXPECTED_REPORT_KEYS.issubset(report)
    assert len(report) == len(EXPECTED_REPORT_KEYS)
    assert report["schema_version"] == SCHEMA_VERSION
    assert report["tool"] == "fractalpus.security.cbom_scanner"

    findings = report["findings"]
    assert isinstance(findings, list)

    sort_keys = []
    status_counts = {
        STATUS_CNSA2_APPROVED: 0,
        STATUS_TRANSITIONAL: 0,
        STATUS_DEPRECATED_BLOCKED: 0,
    }
    by_language: dict[str, int] = {}
    by_category: dict[str, int] = {}

    for item in findings:
        assert EXPECTED_FINDING_KEYS.issubset(item)
        assert len(item) == len(EXPECTED_FINDING_KEYS)
        assert isinstance(item["file"], str)
        assert "\\" not in item["file"]
        assert not item["file"].startswith("/")
        assert isinstance(item["line"], int) and item["line"] >= 1
        assert isinstance(item["language"], str) and item["language"]
        assert isinstance(item["primitive"], str) and item["primitive"]
        assert isinstance(item["category"], str) and item["category"]
        assert item["status"] in status_counts

        sort_keys.append(
            (
                item["file"],
                item["line"],
                item["status"],
                item["category"],
                item["primitive"],
            )
        )
        status_counts[item["status"]] += 1
        by_language[item["language"]] = by_language.get(item["language"], 0) + 1
        by_category[item["category"]] = by_category.get(item["category"], 0) + 1

    assert sort_keys == sorted(sort_keys)

    summary = report["summary"]
    assert EXPECTED_SUMMARY_KEYS.issubset(summary)
    assert len(summary) == len(EXPECTED_SUMMARY_KEYS)
    assert summary["total"] == len(findings)
    assert summary["cnsa2_approved"] == status_counts[STATUS_CNSA2_APPROVED]
    assert summary["transitional"] == status_counts[STATUS_TRANSITIONAL]
    assert summary["deprecated_blocked"] == status_counts[STATUS_DEPRECATED_BLOCKED]
    assert summary["by_language"] == dict(sorted(by_language.items()))
    assert summary["by_category"] == dict(sorted(by_category.items()))
    assert list(summary["by_language"]) == sorted(summary["by_language"])
    assert list(summary["by_category"]) == sorted(summary["by_category"])


def test_deterministic_cbom_json_and_schema(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_fixture(
        repo,
        "pkg/zeta.py",
        'import hashlib\nDIGEST = hashlib.sha384(b"ok").hexdigest()\nALGO = "ML-KEM-1024"\n',
    )
    _write_fixture(
        repo,
        "pkg/alpha.py",
        'DIGEST = "SHA-256"\nSIG = "SLH-DSA"\n',
    )
    _write_fixture(
        repo,
        "infra/tls.yml",
        "cipher_suite: AES-256\nkem: ML-KEM-1024\n",
    )

    cbom_first = tmp_path / "out1" / "CBOM.json"
    cbom_second = tmp_path / "out2" / "CBOM.json"

    proc1 = _run_gate("--repo-root", str(repo), "--emit-cbom", str(cbom_first), "--json")
    proc2 = _run_gate("--repo-root", str(repo), "--emit-cbom", str(cbom_second), "--json")

    assert proc1.returncode == 0, proc1.stderr
    assert proc2.returncode == 0, proc2.stderr
    assert cbom_first.exists()
    assert cbom_second.exists()

    bytes1 = cbom_first.read_bytes()
    bytes2 = cbom_second.read_bytes()
    assert bytes1 == bytes2
    assert proc1.stdout == proc2.stdout

    report = json.loads(bytes1.decode("utf-8"))
    _assert_report_schema(report)
    assert report["summary"]["files_scanned"] == 3
    assert report["summary"]["deprecated_blocked"] == 0
    assert report["summary"]["cnsa2_approved"] >= 4
    assert report["summary"]["transitional"] >= 1
    assert [f["file"] for f in report["findings"]] == sorted(f["file"] for f in report["findings"])
    assert not has_blocked_findings(report)
    assert format_blocked_findings(report) == []

    helper_out = tmp_path / "helper" / "CBOM.json"
    written = write_cbom_json(scan_repository(repo), helper_out)
    assert written == helper_out
    assert helper_out.read_bytes() == bytes1


@pytest.mark.parametrize(
    ("rel_path", "snippet", "expected_line", "expected_token"),
    [
        ("crypto/ed_call.py", "key = Ed25519PrivateKey.generate()\n", 1, "ed25519"),
        ("crypto/ed_str.py", 'SCHEME = "ed25519"\n', 1, "ed25519"),
        ("crypto/curve_secp.py", 'CURVE = "SECP256R1"\n', 1, "secp256r1"),
        ("crypto/curve_p256.py", 'CURVE = "P-256"\n', 1, "p-256"),
        ("crypto/curve_prime.py", 'CURVE = "prime256v1"\n', 1, "prime256v1"),
        ("crypto/dh22.py", 'GROUP = "DH group 22"\n', 1, "22"),
        ("crypto/dh23.py", 'GROUP = "DH group 23"\n', 1, "23"),
        ("crypto/dh24.py", 'GROUP = "DH group 24"\n', 1, "24"),
        ("crypto/legacy_dsa.py", 'SIGN_ALGO = "DSA"\n', 1, "dsa"),
        ("crypto/pairing_bn.py", 'PAIRING = "BN254"\n', 1, "bn254"),
        ("crypto/pairing_bls.py", 'PAIRING = "BLS12-381"\n', 1, "bls12"),
        ("crypto/pairing_generic.py", 'PAIRING = "ec_pairing"\n', 1, "pairing"),
        ("crypto/hash_sha1_call.py", 'import hashlib\nd = hashlib.sha1(b"x")\n', 2, "sha-1"),
        ("crypto/hash_md5_call.py", 'import hashlib\nd = hashlib.md5(b"x")\n', 2, "md5"),
        ("crypto/hash_sha1_new.py", 'import hashlib\nd = hashlib.new("sha1")\n', 2, "sha-1"),
        ("crypto/hash_md5_new.py", 'import hashlib\nd = hashlib.new("md5")\n', 2, "md5"),
    ],
)
def test_adversarial_deprecated_primitives_blocked(
    tmp_path: Path,
    rel_path: str,
    snippet: str,
    expected_line: int,
    expected_token: str,
) -> None:
    repo = tmp_path / "repo"
    _write_fixture(repo, rel_path, snippet)

    report = scan_repository(repo)
    _assert_report_schema(report)
    assert has_blocked_findings(report) is True

    blocked = [f for f in report["findings"] if f["status"] == STATUS_DEPRECATED_BLOCKED]
    assert blocked, f"Expected blocked finding for {rel_path!r}"
    assert any(
        f["file"] == rel_path
        and f["line"] == expected_line
        and expected_token in f["primitive"].lower()
        for f in blocked
    ), f"Expected blocked finding at {rel_path}:{expected_line} matching {expected_token!r}, got {blocked}"

    proc_json = _run_gate("--repo-root", str(repo), "--json")
    assert proc_json.returncode == 1
    cli_report = json.loads(proc_json.stdout)
    _assert_report_schema(cli_report)
    assert cli_report == report

    proc_human = _run_gate("--repo-root", str(repo))
    assert proc_human.returncode == 1
    combined_output = proc_human.stdout + proc_human.stderr
    assert f"{rel_path}:{expected_line}" in combined_output
    matched = [f for f in blocked if f["line"] == expected_line and expected_token in f["primitive"].lower()]
    assert any(f"[{f['category']}]" in combined_output for f in matched)


def test_clean_cnsa2_approved_fixtures_pass(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_fixture(
        repo,
        "cnsa2_suite.py",
        (
            "import hashlib\n"
            'HASH_A = "SHA-384"\n'
            'HASH_B = "SHA-512"\n'
            'SIG_A = "SLH-DSA"\n'
            'SIG_B = "ML-DSA-87"\n'
            'KEM = "ML-KEM-1024"\n'
            'CIPHER = "AES-256"\n'
            'D1 = hashlib.sha384(b"ok").hexdigest()\n'
            'D2 = hashlib.sha512(b"ok").hexdigest()\n'
        ),
    )

    report = scan_repository(repo)
    _assert_report_schema(report)
    assert not has_blocked_findings(report)
    assert report["summary"]["deprecated_blocked"] == 0
    assert report["summary"]["transitional"] == 0
    assert report["summary"]["cnsa2_approved"] >= 8

    primitives_lower = {f["primitive"].lower() for f in report["findings"]}
    for expected in ("sha-384", "sha-512", "slh-dsa", "ml-dsa-87", "ml-kem-1024", "aes-256"):
        assert any(expected in p for p in primitives_lower), (
            f"Missing CNSA 2.0 finding for {expected!r} in {sorted(primitives_lower)}"
        )
    by_line = {f["line"]: f["primitive"].lower() for f in report["findings"]}
    assert "sha-384" in by_line.get(8, "")
    assert "sha-512" in by_line.get(9, "")

    proc = _run_gate("--repo-root", str(repo), "--json")
    assert proc.returncode == 0, proc.stderr


def test_transitional_fixtures_pass(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_fixture(
        repo,
        "transitional_suite.py",
        (
            'HASH = "SHA-256"\n'
            'RSA_A = "RSA-3072"\n'
            'RSA_B = "RSA-4096"\n'
            'KEX = "X25519"\n'
            'HYBRID_SIG = "ed25519+ML-DSA-87"\n'
        ),
    )

    report = scan_repository(repo)
    _assert_report_schema(report)
    assert not has_blocked_findings(report)
    assert report["summary"]["deprecated_blocked"] == 0
    assert report["summary"]["transitional"] >= 5

    transitional = [f for f in report["findings"] if f["status"] == STATUS_TRANSITIONAL]
    primitives_lower = {f["primitive"].lower() for f in transitional}
    for expected in ("sha-256", "rsa-3072", "rsa-4096", "x25519"):
        assert any(expected in p for p in primitives_lower), (
            f"Missing transitional finding for {expected!r} in {sorted(primitives_lower)}"
        )
    assert not any(
        f["status"] == STATUS_DEPRECATED_BLOCKED and "ed25519" in f["primitive"].lower()
        for f in report["findings"]
    )

    proc = _run_gate("--repo-root", str(repo))
    assert proc.returncode == 0, proc.stderr


def test_negative_false_positive_dsa_variants(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_fixture(
        repo,
        "dsa_variants.py",
        (
            'SIG_SLH = "SLH-DSA"\n'
            'SIG_ML = "ML-DSA-87"\n'
            'SIG_EC = "ECDSA"\n'
        ),
    )

    report = scan_repository(repo)
    _assert_report_schema(report)
    assert report["summary"]["deprecated_blocked"] == 0
    assert not has_blocked_findings(report)

    proc = _run_gate("--repo-root", str(repo))
    assert proc.returncode == 0, proc.stderr


def test_python_docstrings_and_comments_ignored_while_real_code_flagged(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    py_file = _write_fixture(
        repo,
        "policy_and_code.py",
        (
            '"""Reject DSA, MD5, SHA-1, P-256, SECP256R1, ed25519, BN254, and DH group 22."""\n'
            "\n"
            "# Comment mentioning DSA, MD5, SHA-1, P-256, SECP256R1, ed25519, BN254, DH group 22\n"
            "import hashlib\n"
            "\n"
            "class Policy:\n"
            '    """Class doc forbidding MD5, SHA-1, DSA, P-256, SECP256R1, ed25519, BN254, DH group 22."""\n'
            "\n"
            "    def check(self) -> str:\n"
            '        """Method doc forbidding MD5, SHA-1, DSA, P-256, SECP256R1, ed25519, BN254, DH group 22."""\n'
            "        # Inline explanation about DH group 22 and BN254\n"
            '        return hashlib.sha384(b"safe").hexdigest()\n'
            "\n"
            'BAD_HASH = hashlib.md5(b"oops").hexdigest()\n'
            'BAD_CURVE = "SECP256R1"\n'
        ),
    )

    findings = scan_file(py_file, repo_root=repo)
    blocked = [f for f in findings if f.status == STATUS_DEPRECATED_BLOCKED]
    assert {f.line for f in blocked} == {14, 15}
    assert any("md5" in f.primitive.lower() and f.line == 14 for f in blocked)
    assert any("secp256r1" in f.primitive.lower() and f.line == 15 for f in blocked)
    assert all(f.line not in {1, 3, 7, 10, 11} for f in findings)


def test_multilanguage_fixtures_and_comment_skipping(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    assert {".py", ".blood", ".rs", ".yml", ".yaml"}.issubset(SUPPORTED_EXTENSIONS)

    _write_fixture(
        repo,
        "src/clean.blood",
        "// Avoid MD5, SHA-1, DSA, P-256, BN254, DH group 22\nlet alg = \"ML-DSA-87\";\n",
    )
    _write_fixture(
        repo,
        "src/bad.rs",
        "// Legacy note: do not use MD5 or P-256\nconst PAIRING: &str = \"BN254\";\n",
    )
    _write_fixture(
        repo,
        "config/clean.yml",
        "# Deprecated: MD5, SHA-1, ed25519, SECP256R1\nkex: ML-KEM-1024\n",
    )
    _write_fixture(
        repo,
        "config/bad.yaml",
        "# Comment with DSA and DH group 23\ncurve: P-256\n",
    )

    report = scan_repository(repo)
    _assert_report_schema(report)
    assert report["summary"]["files_scanned"] == 4
    assert report["summary"]["by_language"] == {
        "blood": 1,
        "rust": 1,
        "yaml": 2,
    }

    blocked = [f for f in report["findings"] if f["status"] == STATUS_DEPRECATED_BLOCKED]
    assert len(blocked) == 2
    assert {(f["file"], f["line"], f["language"]) for f in blocked} == {
        ("src/bad.rs", 2, "rust"),
        ("config/bad.yaml", 2, "yaml"),
    }


def test_changed_files_scoping_and_invalid_repo_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_fixture(repo, "clean.py", 'ALGO = "ML-KEM-1024"\n')
    _write_fixture(repo, "bad.py", 'ALGO = "MD5"\n')

    proc_clean = _run_gate("--repo-root", str(repo), "--changed-files", "clean.py", "--json")
    assert proc_clean.returncode == 0, proc_clean.stderr
    clean_report = json.loads(proc_clean.stdout)
    _assert_report_schema(clean_report)
    assert clean_report["summary"]["files_scanned"] == 1
    assert clean_report["summary"]["deprecated_blocked"] == 0

    proc_bad = _run_gate("--repo-root", str(repo), "--changed-files", "bad.py")
    assert proc_bad.returncode == 1
    assert "bad.py:1" in (proc_bad.stdout + proc_bad.stderr)

    missing_root = tmp_path / "does_not_exist"
    proc_missing = _run_gate("--repo-root", str(missing_root))
    assert proc_missing.returncode == 2


def test_cbom_cmd_live_entrypoint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _write_fixture(repo, "clean.py", 'ALGO = "ML-KEM-1024"\n')
    _write_fixture(repo, "bad.py", 'ALGO = "MD5"\n')

    spec = get_command_spec("cbom")
    assert spec is not None
    assert spec.name == "cbom"
    assert spec.group == "security"

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    cbom_cmd.register_parser(subparsers)

    out_cbom = tmp_path / "out" / "CBOM.json"
    args_clean = parser.parse_args(
        [
            "cbom",
            "scan",
            "--repo-root",
            str(repo),
            "--changed-files",
            "clean.py",
            "--emit-cbom",
            str(out_cbom),
            "--json",
        ]
    )
    assert cbom_cmd.cmd_cbom(args_clean) == 0
    clean_out = capsys.readouterr().out
    clean_report = json.loads(clean_out)
    _assert_report_schema(clean_report)
    assert clean_report["summary"]["files_scanned"] == 1
    assert clean_report["summary"]["deprecated_blocked"] == 0
    assert out_cbom.exists()
    assert json.loads(out_cbom.read_text(encoding="utf-8")) == clean_report

    args_bad = parser.parse_args(["cbom", "scan", "--repo-root", str(repo)])
    assert cbom_cmd.cmd_cbom(args_bad) == 1
    bad_out = capsys.readouterr().out
    assert "bad.py:1" in bad_out
    assert "PQC crypto hygiene FAILED" in bad_out

    args_missing = parser.parse_args(
        ["cbom", "scan", "--repo-root", str(tmp_path / "missing")]
    )
    assert cbom_cmd.cmd_cbom(args_missing) == 2
    assert "does not exist" in capsys.readouterr().err

    args_usage = parser.parse_args(["cbom"])
    assert cbom_cmd.cmd_cbom(args_usage) == 2
    assert "usage: fractalpus cbom scan" in capsys.readouterr().err

