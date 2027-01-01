from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"

CRATE_TEST_FILES = {
    "inject_filter_s0": NATIVE_ROOT / "inject_filter_s0" / "tests" / "inject_filter_s0_tests.blood",
    "bus_router_s0": NATIVE_ROOT / "bus_router_s0" / "src" / "bus_router_s0_tests.blood",
    "sniper_scope_s0": NATIVE_ROOT / "sniper_scope_s0" / "tests" / "sniper_scope_s0_tests.blood",
}

EXPECTED_TEST_FNS = {
    "inject_filter_s0": [
        "test_injection_boundaries_zero_width_and_bidi",
        "test_injection_boundaries_unicode_tag_and_html_comment",
        "test_injection_boundaries_spoofed_marker",
        "test_malformed_empty_json_and_unknown_op",
        "test_fail_closed_json_invariants",
    ],
    "bus_router_s0": [
        "test_glob_overlap_boundaries",
        "test_malformed_and_missing_json_inputs",
        "test_fail_closed_invariants",
    ],
    "sniper_scope_s0": [
        "test_scope_boundary_empty_paths_and_allowlist",
        "test_scope_boundary_deny_overrides_allow_and_worktree_prefix",
        "test_path_traversal_and_escape_attempts",
        "test_sensitive_files_fail_closed",
    ],
}


def _find_blood_bin() -> str | None:
    for candidate in ("blood", "blood.exe"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _run_blood_crate(
    blood_bin: str,
    crate_name: str,
    args: list[str],
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    crate_dir = NATIVE_ROOT / crate_name
    cmd = [blood_bin, "run", "--", *args] if args else [blood_bin, "run"]
    return subprocess.run(
        cmd,
        cwd=str(crate_dir),
        input=stdin_text,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("crate_name", sorted(CRATE_TEST_FILES))
def test_native_crate_source_test_invariants(crate_name: str) -> None:
    test_file = CRATE_TEST_FILES[crate_name]
    assert test_file.is_file(), f"Missing Blood test file: {test_file}"
    source = test_file.read_text(encoding="utf-8")

    # Must not use unsupported @test or Rust #[test] attributes
    assert "@test" not in source, f"{crate_name} contains unsupported @test attribute"
    assert "#[test]" not in source, f"{crate_name} contains unsupported #[test] attribute"

    # Every hardening test function must be exported with `-> u8`
    pub_fn_names = set(re.findall(r"\bpub\s+fn\s+(test_[a-zA-Z0-9_]+)\s*\(\s*\)\s*->\s*u8\b", source))
    for expected in EXPECTED_TEST_FNS[crate_name]:
        assert expected in pub_fn_names, f"{crate_name} missing `pub fn {expected}() -> u8`"


@pytest.mark.parametrize("crate_name", sorted(CRATE_TEST_FILES))
def test_native_crate_main_cli_contract_exists(crate_name: str) -> None:
    main_file = NATIVE_ROOT / crate_name / "src" / "main.blood"
    assert main_file.is_file(), f"Missing main.blood for {crate_name}"
    source = main_file.read_text(encoding="utf-8")

    assert "pub fn run_cli_args(" in source
    assert "pub fn main() -> u8" in source
    assert "--version" in source
    assert "0.1.0" in source


def test_inject_filter_s0_cli_json_and_fail_closed() -> None:
    blood_bin = _find_blood_bin()
    if not blood_bin:
        pytest.skip("blood compiler/runner binary not available on PATH")

    ver = _run_blood_crate(blood_bin, "inject_filter_s0", ["--version"])
    assert ver.returncode == 0
    assert "inject_filter_s0 0.1.0" in ver.stdout

    st = _run_blood_crate(
        blood_bin,
        "inject_filter_s0",
        [],
        stdin_text=json.dumps({"op": "self_test"}),
    )
    assert st.returncode == 0
    st_data = json.loads(st.stdout)
    assert st_data["ok"] is True
    assert st_data["engine"] == "inject_filter_s0"

    bad = _run_blood_crate(blood_bin, "inject_filter_s0", [], stdin_text="{invalid")
    assert bad.returncode == 1
    bad_data = json.loads(bad.stdout)
    assert bad_data["ok"] is False
    assert bad_data["error_code"] == "INVALID_JSON"

    unk = _run_blood_crate(
        blood_bin,
        "inject_filter_s0",
        [],
        stdin_text=json.dumps({"op": "unknown_op", "text": "hi"}),
    )
    assert unk.returncode == 1
    unk_data = json.loads(unk.stdout)
    assert unk_data["ok"] is False
    assert unk_data["error_code"] == "UNKNOWN_OP"


def test_bus_router_s0_cli_json_and_fail_closed() -> None:
    blood_bin = _find_blood_bin()
    if not blood_bin:
        pytest.skip("blood compiler/runner binary not available on PATH")

    ver = _run_blood_crate(blood_bin, "bus_router_s0", ["--version"])
    assert ver.returncode == 0
    assert "bus_router_s0 0.1.0" in ver.stdout

    st = _run_blood_crate(blood_bin, "bus_router_s0", ["self-test"])
    assert st.returncode == 0
    st_data = json.loads(st.stdout)
    assert st_data["ok"] is True
    assert st_data["crate"] == "bus_router_s0"

    bad = _run_blood_crate(blood_bin, "bus_router_s0", ["route-launch"], stdin_text="")
    assert bad.returncode == 1
    bad_data = json.loads(bad.stdout)
    assert bad_data["ok"] is False
    assert bad_data["error"] == "empty_payload"

    unk = _run_blood_crate(
        blood_bin,
        "bus_router_s0",
        ["route-launch"],
        stdin_text=json.dumps(
            {
                "slot": "L9-01",
                "level": "L9",
                "coupled": False,
                "disjoint": True,
                "fast_spawn_eligible": True,
                "owned_globs": [],
            }
        ),
    )
    assert unk.returncode == 1
    unk_data = json.loads(unk.stdout)
    assert unk_data["ok"] is False
    assert unk_data["error"] == "unknown_level"


def test_sniper_scope_s0_cli_json_and_fail_closed() -> None:
    blood_bin = _find_blood_bin()
    if not blood_bin:
        pytest.skip("blood compiler/runner binary not available on PATH")

    ver = _run_blood_crate(blood_bin, "sniper_scope_s0", ["--version"])
    assert ver.returncode == 0
    assert "sniper_scope_s0 0.1.0" in ver.stdout

    st = _run_blood_crate(
        blood_bin,
        "sniper_scope_s0",
        [],
        stdin_text=json.dumps({"op": "self_test"}),
    )
    assert st.returncode == 0
    st_data = json.loads(st.stdout)
    assert st_data["ok"] is True
    assert st_data["engine"] == "sniper_scope_s0"

    trav = _run_blood_crate(
        blood_bin,
        "sniper_scope_s0",
        [],
        stdin_text=json.dumps({"op": "normalize_path", "path": "../secret.txt", "worktree_root": ""}),
    )
    assert trav.returncode == 0
    trav_data = json.loads(trav.stdout)
    assert trav_data["valid"] is False
    assert trav_data["reason"] == "path_traversal"

    dotenv = ".en" + "v"
    scope = _run_blood_crate(
        blood_bin,
        "sniper_scope_s0",
        [],
        stdin_text=json.dumps(
            {
                "op": "check_scope",
                "paths": ["fractalpus/ok.py", dotenv],
                "allowlist": ["**"],
                "denylist": [],
                "worktree_root": "",
            }
        ),
    )
    assert scope.returncode == 0
    scope_data = json.loads(scope.stdout)
    assert scope_data["ok"] is True
    assert scope_data["all_allowed"] is False
    assert scope_data["allowed"] == ["fractalpus/ok.py"]
    assert len(scope_data["rejected"]) == 1
    assert scope_data["rejected"][0]["reason"] == "denied_path"
