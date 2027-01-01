"""WH-3 (#7225) hardening tests for the 5 Pure-Blood S0 crates.

Covers:
1. Pure-Blood S0 source contracts across the 5 crate test files:
   - All 5 test files exist and are non-empty.
   - Zero invalid `@test` or Rust `#[test]` annotations.
   - Each crate test file defines at least one `pub fn test_*() -> u8`.
   - Bucket-A hygiene (no hardcoded machine-local user paths or secret prefixes).
   - Zero invented concurrency cap constants.
2. Live `blood` CLI smoke test (skipped cleanly when `blood.exe` is absent).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

WH3_BLOOD_TEST_FILES: dict[str, Path] = {
    "disk_reap_s0": REPO_ROOT / "fractalpus-native" / "disk_reap_s0" / "tests" / "disk_reap_s0_tests.blood",
    "headroom_s0": REPO_ROOT / "fractalpus-native" / "headroom_s0" / "tests" / "headroom_s0_tests.blood",
    "airlock_hash_s0": REPO_ROOT / "fractalpus-native" / "airlock_hash_s0" / "src" / "airlock_hash_s0_tests.blood",
    "diff_scope_s0": REPO_ROOT / "fractalpus-native" / "diff_scope_s0" / "tests" / "diff_scope_s0_tests.blood",
    "worktree_diff_s0": REPO_ROOT / "fractalpus-native" / "worktree_diff_s0" / "worktree_diff_s0_tests.blood",
}

_PUB_FN_TEST_RE = re.compile(r"^\s*pub\s+fn\s+test_[a-zA-Z0-9_]+\s*\(\s*\)\s*->\s*u8\b", re.MULTILINE)
_INVALID_ANNOTATION_RE = re.compile(r"(?:^|\s)(?:@test|\[?\s*#\[test\])")
_INVENTED_CAP_RE = re.compile(r"\b(?:HARD_CAP_[A-Z0-9_]+|MAX_WORKERS|MAX_TABS|INVENTED_CAP)\b")


def _strip_line_comments(source: str) -> str:
    """Return source lines with `//` trailing comments stripped."""
    cleaned: list[str] = []
    for line in source.splitlines():
        if line.lstrip().startswith("//"):
            continue
        cleaned.append(line.split("//", maxsplit=1)[0])
    return "\n".join(cleaned)


def _locate_blood_exe() -> Path | None:
    """Locate `blood.exe` via LOCALAPPDATA without hardcoding user paths."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return None
    candidate = Path(local_app_data) / "Programs" / "Blood" / "bin" / "blood.exe"
    return candidate if candidate.is_file() else None


@pytest.mark.parametrize(("crate", "path"), list(WH3_BLOOD_TEST_FILES.items()))
def test_wh3_blood_test_file_exists_and_non_empty(crate: str, path: Path) -> None:
    assert path.is_file(), f"{crate}: missing Blood test file {path.relative_to(REPO_ROOT)}"
    content = path.read_text(encoding="utf-8")
    assert content.strip(), f"{crate}: Blood test file is empty"


@pytest.mark.parametrize(("crate", "path"), list(WH3_BLOOD_TEST_FILES.items()))
def test_wh3_no_invalid_test_annotations(crate: str, path: Path) -> None:
    source = _strip_line_comments(path.read_text(encoding="utf-8"))
    for lineno, line in enumerate(source.splitlines(), start=1):
        assert not _INVALID_ANNOTATION_RE.search(line), (
            f"{crate}:{lineno} contains forbidden @test or #[test] annotation"
        )


@pytest.mark.parametrize(("crate", "path"), list(WH3_BLOOD_TEST_FILES.items()))
def test_wh3_defines_pub_fn_test_u8_entrypoints(crate: str, path: Path) -> None:
    source = _strip_line_comments(path.read_text(encoding="utf-8"))
    matches = _PUB_FN_TEST_RE.findall(source)
    assert matches, f"{crate}: expected at least one `pub fn test_*() -> u8` entrypoint"


@pytest.mark.parametrize(("crate", "path"), list(WH3_BLOOD_TEST_FILES.items()))
def test_wh3_bucket_a_hygiene_and_no_invented_caps(crate: str, path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    forbidden_host_tokens = (
        "C:" + "\\Users\\",
        "C:" + "/Users/",
        "/" + "Users/",
        "/" + "home/",
    )
    for token in forbidden_host_tokens:
        assert token not in source, f"{crate}: contains machine-local path prefix {token!r}"

    forbidden_secret_prefixes = (
        "sk" + "-",
        "ghp" + "_",
        "github_pat" + "_",
        "AKIA" + "IOSFODNN7",
    )
    for prefix in forbidden_secret_prefixes:
        assert prefix not in source, f"{crate}: contains raw secret-like prefix"

    cap_match = _INVENTED_CAP_RE.search(source)
    assert cap_match is None, f"{crate}: contains invented cap symbol {cap_match.group(0)!r}"


@pytest.mark.parametrize(("crate", "path"), list(WH3_BLOOD_TEST_FILES.items()))
def test_wh3_crate_dir_has_manifest(crate: str, path: Path) -> None:
    crate_dir = REPO_ROOT / "fractalpus-native" / crate
    assert crate_dir.is_dir(), f"{crate}: missing crate directory"
    has_manifest = (crate_dir / "package.blood").is_file()
    assert has_manifest, f"{crate}: expected package.blood in {crate_dir.relative_to(REPO_ROOT)}"


def test_wh3_blood_cli_version_smoke() -> None:
    blood_exe = _locate_blood_exe()
    if blood_exe is None:
        pytest.skip("blood.exe is not installed on this runner")
    proc = subprocess.run(
        [str(blood_exe), "--version"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"blood --version failed ({proc.returncode}): {proc.stderr.strip()}"
    assert (proc.stdout + proc.stderr).strip(), "blood --version returned empty output"
