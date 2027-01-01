"""Behavioral tests for plural Rust test file recognition in check_organ_wiring."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "check_organ_wiring.py"


def _load_check_organ_wiring():
    spec = importlib.util.spec_from_file_location("check_organ_wiring_rs_plural", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_COW = _load_check_organ_wiring()


@pytest.mark.parametrize(
    "rel_path",
    [
        "crates/demo/src/tests_desktop_input.rs",
        "crates/demo/src/input_tests.rs",
        "crates/demo/src/cli_cells/tests_args.rs",
        "crates/demo/src/cli_cells/args_tests.rs",
        "TESTS_SMOKE.RS",
        "SMOKE_TESTS.RS",
    ],
)
def test_plural_rs_test_patterns_are_recognized(rel_path: str) -> None:
    assert _COW._is_rs_test_or_entry(rel_path) is True


@pytest.mark.parametrize(
    "rel_path",
    [
        "crates/demo/src/test_desktop_input.rs",
        "crates/demo/src/input_test.rs",
        "crates/demo/tests/integration.rs",
        "crates/demo/test/unit.rs",
        "crates/demo/benches/perf.rs",
        "crates/demo/examples/demo.rs",
        "crates/demo/src/bin/tool.rs",
        "crates/demo/src/main.rs",
        "crates/demo/src/lib.rs",
        "crates/demo/src/mod.rs",
        "crates/demo/build.rs",
        "crates/demo/src/tests.rs",
    ],
)
def test_existing_rs_test_and_entry_patterns_preserved(rel_path: str) -> None:
    assert _COW._is_rs_test_or_entry(rel_path) is True


@pytest.mark.parametrize(
    "rel_path",
    [
        "src/contest.rs",
        "src/latest.rs",
        "src/protests.rs",
        "src/cli_cells/args_input.rs",
        "src/attest_helper.rs",
        "src/protests_handler.rs",
        "crates/demo/src/testing_utils.rs",
        "crates/demo/src/contest_tests_helper.rs",
    ],
)
def test_non_test_rs_modules_not_falsely_exempt(rel_path: str) -> None:
    assert _COW._is_rs_test_or_entry(rel_path) is False
