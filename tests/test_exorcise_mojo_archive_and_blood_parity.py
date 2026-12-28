"""Tests for Mojo archival hygiene and Blood subtractive parity gate."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from fractalpus.sovereign.blood_subtractive_parity_gate import (
    BloodParityCutoverDeclaration,
    PythonDiffStat,
    evaluate_subtractive_parity,
    parse_git_numstat,
    parse_parity_manifest,
    verify_git_range,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Repo hygiene assertions
# ---------------------------------------------------------------------------


def test_repo_hygiene_mojo_dir_absent() -> None:
    proc = subprocess.run(
        ["git", "ls-files", "fractalpus-mojo"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == ""


def test_repo_hygiene_mojo_parity_harness_absent() -> None:
    assert not (REPO_ROOT / "fractalpus" / "sovereign" / "mojo_parity_harness.py").exists()


def test_repo_hygiene_no_dangling_mojo_parity_harness_refs() -> None:
    this_file = Path(__file__).resolve()
    scan_dirs = [
        REPO_ROOT / "fractalpus",
        REPO_ROOT / "scripts",
        REPO_ROOT / "hooks",
        REPO_ROOT / "tests",
    ]
    offenders: list[str] = []
    for scan_dir in scan_dirs:
        if not scan_dir.exists():
            continue
        for candidate in scan_dir.rglob("*.py"):
            if candidate.resolve() == this_file:
                continue
            text = candidate.read_text(encoding="utf-8", errors="ignore")
            if "mojo_parity_harness" in text:
                offenders.append(str(candidate.relative_to(REPO_ROOT)))
    assert offenders == [], f"Dangling mojo_parity_harness references found: {offenders}"


# ---------------------------------------------------------------------------
# Gate behavioral tests
# ---------------------------------------------------------------------------


def test_empty_declarations_returns_not_applicable() -> None:
    receipt = evaluate_subtractive_parity([], [])
    assert receipt.passed is True
    assert receipt.verdict == "NOT_APPLICABLE"
    assert receipt.declarations_checked == 0
    assert receipt.net_python_loc_delta == 0
    assert re.fullmatch(r"[0-9a-f]{64}", receipt.receipt_sha256)


def test_additive_only_blood_parity_fails_with_no_python_deletion() -> None:
    decl = BloodParityCutoverDeclaration(
        crate_name="blood-core",
        blood_paths=("crates/blood-core/src/lib.rs",),
        superseded_python_paths=("fractalpus/core/legacy.py",),
    )
    receipt = evaluate_subtractive_parity([decl], [])
    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    codes = {v.code for v in receipt.violations}
    assert "ADDITIVE_BLOAT_NO_PYTHON_DELETION" in codes
    assert "PR_NET_PYTHON_LOC_NOT_NEGATIVE" in codes


def test_net_positive_python_diff_fails() -> None:
    decl = BloodParityCutoverDeclaration(
        crate_name="blood-core",
        blood_paths=("crates/blood-core/src/lib.rs",),
        superseded_python_paths=("fractalpus/core/legacy.py",),
    )
    diffs = [
        PythonDiffStat(
            path="fractalpus/core/legacy.py",
            added_loc=20,
            deleted_loc=10,
            status="modified",
        )
    ]
    receipt = evaluate_subtractive_parity([decl], diffs)
    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    assert receipt.net_python_loc_delta == 10
    codes = {v.code for v in receipt.violations}
    assert "ADDITIVE_BLOAT_NET_PYTHON_GROWTH" in codes


def test_empty_superseded_python_paths_fails_closed() -> None:
    decl = BloodParityCutoverDeclaration(
        crate_name="blood-core",
        blood_paths=("crates/blood-core/src/lib.rs",),
        superseded_python_paths=(),
    )
    receipt = evaluate_subtractive_parity([decl], [])
    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    codes = {v.code for v in receipt.violations}
    assert "MISSING_SUPERSEDED_PYTHON_PATHS" in codes


def test_true_subtractive_cutover_passes_with_deterministic_sha256() -> None:
    decl = BloodParityCutoverDeclaration(
        crate_name="blood-core",
        blood_paths=("crates/blood-core/src/lib.rs",),
        superseded_python_paths=(r"fractalpus\core\legacy.py",),
    )
    diffs = [
        PythonDiffStat(
            path="fractalpus/core/legacy.py",
            added_loc=0,
            deleted_loc=120,
            status="deleted",
        )
    ]
    r1 = evaluate_subtractive_parity([decl], diffs)
    r2 = evaluate_subtractive_parity([decl], diffs)

    assert r1.passed is True
    assert r1.verdict == "PASS"
    assert r1.net_python_loc_delta == -120
    assert r1.superseded_modules_deleted == ("fractalpus/core/legacy.py",)
    assert r1.superseded_modules_thinned == ()
    assert r1.violations == ()
    assert r1.receipt_sha256 == r2.receipt_sha256


def test_facade_thinned_cutover_passes() -> None:
    decl = BloodParityCutoverDeclaration(
        crate_name="blood-facade",
        blood_paths=("crates/blood-facade/src/lib.rs",),
        superseded_python_paths=("fractalpus/core/shim.py",),
        facade_mode=True,
        max_facade_loc=80,
    )
    diffs = [
        PythonDiffStat(
            path="fractalpus/core/shim.py",
            added_loc=5,
            deleted_loc=95,
            status="modified",
            remaining_loc=40,
        )
    ]
    receipt = evaluate_subtractive_parity([decl], diffs)
    assert receipt.passed is True
    assert receipt.verdict == "PASS"
    assert receipt.superseded_modules_thinned == ("fractalpus/core/shim.py",)
    assert receipt.violations == ()


def test_facade_exceeding_max_loc_fails() -> None:
    decl = BloodParityCutoverDeclaration(
        crate_name="blood-facade",
        blood_paths=("crates/blood-facade/src/lib.rs",),
        superseded_python_paths=("fractalpus/core/shim.py",),
        facade_mode=True,
        max_facade_loc=80,
    )
    diffs = [
        PythonDiffStat(
            path="fractalpus/core/shim.py",
            added_loc=2,
            deleted_loc=30,
            status="modified",
            remaining_loc=120,
        )
    ]
    receipt = evaluate_subtractive_parity([decl], diffs)
    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    assert any(v.code == "FACADE_EXCEEDS_MAX_LOC" for v in receipt.violations)


def test_parse_git_numstat_handles_renames_binary_and_windows_paths() -> None:
    numstat = "\n".join(
        [
            "0\t50\tfractalpus\\old_mod.py",
            "-\t-\tfractalpus/binary_asset.py",
            "1\t10\tfractalpus/{a.py => b.py}",
            "3\t0\tREADME.md",
        ]
    )
    name_status = "\n".join(
        [
            "D\tfractalpus/old_mod.py",
            "M\tfractalpus/binary_asset.py",
            "R090\tfractalpus/a.py\tfractalpus/b.py",
            "M\tREADME.md",
        ]
    )
    stats = parse_git_numstat(numstat, name_status)
    assert [s.path for s in stats] == [
        "fractalpus/old_mod.py",
        "fractalpus/binary_asset.py",
        "fractalpus/b.py",
    ]
    assert stats[0].status == "deleted"
    assert stats[0].deleted_loc == 50
    assert stats[1].added_loc == 0
    assert stats[1].deleted_loc == 0
    assert stats[2].status == "renamed"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def test_verify_git_range_and_cli_end_to_end(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    legacy_py = repo / "pkg" / "legacy.py"
    legacy_py.parent.mkdir(parents=True)
    legacy_py.write_text("".join(f"x_{i} = {i}\n" for i in range(40)), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "baseline")
    base_sha = _git(repo, "rev-parse", "HEAD")

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "declarations": [
                    {
                        "crate_name": "blood-demo",
                        "blood_paths": ["crates/blood-demo/src/lib.rs"],
                        "superseded_python_paths": ["pkg/legacy.py"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # Commit 1: additive-only (adds new python file, does not delete legacy.py)
    extra_py = repo / "pkg" / "extra.py"
    extra_py.write_text("y = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "additive only")

    fail_receipt = verify_git_range(repo, base_sha, "HEAD", manifest_path=manifest_path)
    assert fail_receipt.passed is False
    assert fail_receipt.verdict == "FAIL"
    assert any(v.code == "ADDITIVE_BLOAT_NO_PYTHON_DELETION" for v in fail_receipt.violations)

    # Commit 2: true subtractive cutover (delete legacy.py)
    legacy_py.unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "subtractive cutover")

    pass_receipt = verify_git_range(repo, base_sha, "HEAD", manifest_path=manifest_path)
    assert pass_receipt.passed is True
    assert pass_receipt.verdict == "PASS"
    assert pass_receipt.net_python_loc_delta == -39
    assert pass_receipt.superseded_modules_deleted == ("pkg/legacy.py",)

    # Verify manifest parser round-trip
    parsed = parse_parity_manifest(manifest_path)
    assert len(parsed) == 1
    assert parsed[0].crate_name == "blood-demo"

    # CLI end-to-end check
    json_out = tmp_path / "receipt.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.sovereign.blood_subtractive_parity_gate",
            "--repo-root",
            str(repo),
            "--base-ref",
            base_sha,
            "--head-ref",
            "HEAD",
            "--manifest",
            str(manifest_path),
            "--json-out",
            str(json_out),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["verdict"] == "PASS"
    assert cli_payload["passed"] is True
    assert json_out.is_file()


# ---------------------------------------------------------------------------
# Regression tests (Findings 1-5)
# ---------------------------------------------------------------------------


def test_verify_git_range_ignores_unrelated_base_branch_changes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    legacy_py = repo / "pkg" / "legacy.py"
    legacy_py.parent.mkdir(parents=True)
    legacy_py.write_text("".join(f"x_{i} = {i}\n" for i in range(50)), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main baseline")

    _git(repo, "checkout", "-b", "feature")
    new_mod = repo / "pkg" / "new_mod.py"
    new_mod.write_text("".join(f"y_{i} = {i}\n" for i in range(10)), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feature additive module")

    _git(repo, "checkout", "main")
    legacy_py.unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "main deletes legacy")

    decl = BloodParityCutoverDeclaration(
        crate_name="blood-demo",
        blood_paths=("crates/blood-demo/src/lib.rs",),
        superseded_python_paths=("pkg/legacy.py",),
    )
    receipt = verify_git_range(repo, "main", "feature", declarations=[decl])
    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    assert receipt.total_python_deleted_loc == 0
    assert receipt.total_python_added_loc == 10
    codes = {v.code for v in receipt.violations}
    assert "ADDITIVE_BLOAT_NO_PYTHON_DELETION" in codes


def test_verify_git_range_facade_uses_evaluated_revision_not_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    facade_py = repo / "pkg" / "facade.py"
    facade_py.parent.mkdir(parents=True)
    facade_py.write_text("".join(f"a_{i} = {i}\n" for i in range(150)), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "facade baseline")
    base_sha = _git(repo, "rev-parse", "HEAD")

    facade_py.write_text("".join(f"a_{i} = {i}\n" for i in range(120)), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "facade trimmed to 120")
    head_sha = _git(repo, "rev-parse", "HEAD")

    # Overwrite working tree copy without committing (should not affect evaluated revision)
    facade_py.write_text("".join(f"s_{i} = {i}\n" for i in range(5)), encoding="utf-8")

    decl = BloodParityCutoverDeclaration(
        crate_name="blood-facade",
        blood_paths=("crates/blood-facade/src/lib.rs",),
        superseded_python_paths=("pkg/facade.py",),
        facade_mode=True,
        max_facade_loc=80,
    )
    receipt = verify_git_range(repo, base_sha, head_sha, declarations=[decl])
    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    assert "FACADE_EXCEEDS_MAX_LOC" in {v.code for v in receipt.violations}

    # Direct evaluation with unknown remaining_loc and no repo_root also fails closed
    direct = evaluate_subtractive_parity(
        [decl],
        [
            PythonDiffStat(
                path="pkg/facade.py",
                added_loc=0,
                deleted_loc=30,
                status="modified",
                remaining_loc=None,
            )
        ],
        repo_root=None,
    )
    assert direct.passed is False
    assert "FACADE_EXCEEDS_MAX_LOC" in {v.code for v in direct.violations}


def test_verify_git_range_counts_unicode_quoted_filename(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "core.quotepath", "true")

    legacy_py = repo / "pkg" / "legacy.py"
    legacy_py.parent.mkdir(parents=True)
    legacy_py.write_text("".join(f"x_{i} = {i}\n" for i in range(10)), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "baseline")
    base_sha = _git(repo, "rev-parse", "HEAD")

    legacy_py.unlink()
    unicode_py = repo / "pkg" / "café.py"
    unicode_py.write_text("".join(f"u_{i} = {i}\n" for i in range(100)), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "delete legacy and add unicode file")

    decl = BloodParityCutoverDeclaration(
        crate_name="blood-demo",
        blood_paths=("crates/blood-demo/src/lib.rs",),
        superseded_python_paths=("pkg/legacy.py",),
    )
    receipt = verify_git_range(repo, base_sha, "HEAD", declarations=[decl])
    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    assert receipt.total_python_deleted_loc == 10
    assert receipt.total_python_added_loc == 100
    assert receipt.net_python_loc_delta == 90


def test_verify_git_range_counts_cross_extension_rename(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    legacy_py = repo / "pkg" / "legacy.py"
    legacy_py.parent.mkdir(parents=True)
    legacy_py.write_text("".join(f"x_{i} = {i}\n" for i in range(10)), encoding="utf-8")
    archive_txt = repo / "archive.txt"
    archive_txt.write_text("".join(f"line_{i} = {i}\n" for i in range(100)), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "baseline")
    base_sha = _git(repo, "rev-parse", "HEAD")

    legacy_py.unlink()
    _git(repo, "add", "-A")
    _git(repo, "mv", "archive.txt", "archive.py")
    _git(repo, "commit", "-m", "delete legacy and rename txt to py")

    decl = BloodParityCutoverDeclaration(
        crate_name="blood-demo",
        blood_paths=("crates/blood-demo/src/lib.rs",),
        superseded_python_paths=("pkg/legacy.py",),
    )
    receipt = verify_git_range(repo, base_sha, "HEAD", declarations=[decl])
    assert receipt.passed is False
    assert receipt.verdict == "FAIL"
    assert receipt.total_python_deleted_loc == 10
    assert receipt.total_python_added_loc == 100
    assert receipt.net_python_loc_delta == 90


def test_parse_git_numstat_standalone_zero_added_is_modified() -> None:
    stats = parse_git_numstat("0\t1\tlegacy.py")
    assert stats[0].path == "legacy.py"
    assert stats[0].added_loc == 0
    assert stats[0].deleted_loc == 1
    assert stats[0].status == "modified"


def test_parse_git_numstat_nul_delimited_unicode_path() -> None:
    stats = parse_git_numstat("100\t0\tpkg/café.py\x00", "A\x00pkg/café.py\x00")
    assert stats[0].path == "pkg/café.py"
    assert stats[0].status == "added"
    assert stats[0].added_loc == 100
