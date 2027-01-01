"""Parity test for XB-3: Blood Fast-Path CI speedup & Phase 3 runtime hardening (#7362)."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "blood-fastpath.yml"

TARGET_CRATES = (
    "bus_dispatch",
    "board_ship",
    "cli_doctor_fast",
    "intel",
    "humanizer",
    "podcast",
    "kernel",
)

FORBIDDEN_TEST_ATTR_RE = re.compile(r"^\s*(?:#\[test\]|@test\b)", re.MULTILINE)
BLOOD_TEST_BLOCK_RE = re.compile(
    r'^\s*(?:test\s+"[^"]+"\s*\{|pub\s+fn\s+test_[a-zA-Z0-9_]*\s*\([^)]*\)\s*->\s*u8\s*\{)',
    re.MULTILINE,
)
LOCAL_PATH_RE = re.compile(r'(?:[A-Za-z]:[/\\]Users[/\\]|/Users/|/home/)[A-Za-z0-9_.-]+')


def test_blood_fastpath_no_redundant_5x_workspace_test_rerun() -> None:
    """The per-crate loop must run `blood check`, not re-run `blood test --db "${SHARED_DB}"`."""
    content = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert 'blood test --db "${SHARED_DB}"' in content or '"${BLOOD_EXE}" test --db "${SHARED_DB}"' in content

    loop_match = re.search(
        r'for\s+crate\s+in\s+"\$\{CRATES\[@\]\}";\s*do(?P<body>.*?)\bdone\b',
        content,
        re.DOTALL,
    )
    assert loop_match is not None, "Expected per-crate loop in blood-fastpath.yml"
    loop_body = loop_match.group("body")

    assert 'check --db "${SHARED_DB}"' in loop_body
    assert 'test --db "${SHARED_DB}"' not in loop_body, (
        "Redundant `blood test --db \"${SHARED_DB}\"` found inside per-crate loop"
    )
    assert 'Explicit 5-Crate `blood check`' in content or 'Explicit 5-Crate \\`blood check\\`' in content


def test_target_crates_have_real_behavioral_blood_tests() -> None:
    """All 7 Phase 3 target crates must have real Blood behavioral tests without Rust/decorator syntax."""
    for crate in TARGET_CRATES:
        crate_dir = REPO_ROOT / "fractalpus-native" / crate
        assert crate_dir.is_dir(), f"Missing target crate directory: {crate_dir}"

        test_files = sorted(crate_dir.rglob("*test*.blood"))
        assert test_files, f"No *test*.blood files found in {crate}"

        total_tests = 0
        for tf in test_files:
            text = tf.read_text(encoding="utf-8")
            assert not FORBIDDEN_TEST_ATTR_RE.search(text), (
                f"Forbidden #[test] or @test attribute in {tf.relative_to(REPO_ROOT)}"
            )
            matches = BLOOD_TEST_BLOCK_RE.findall(text)
            total_tests += len(matches)
            if matches:
                assert "assert" in text, f"Test file {tf.relative_to(REPO_ROOT)} lacks assertions"

        assert total_tests >= 1, f"Crate {crate} has zero Blood test blocks"


def test_parity_test_and_workflow_bucket_a_hygiene() -> None:
    """Workflow and this parity test must contain zero hardcoded machine-local user paths."""
    for path in (WORKFLOW_PATH, Path(__file__).resolve()):
        text = path.read_text(encoding="utf-8")
        # Ignore regex definition line itself
        filtered = "\n".join(
            line for line in text.splitlines() if "LOCAL_PATH_RE" not in line
        )
        assert not LOCAL_PATH_RE.search(filtered), f"Machine-local path found in {path.name}"
