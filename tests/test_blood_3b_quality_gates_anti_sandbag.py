"""Lane 3B L2-1 verification suite for native Blood anti-sandbagging quality gates.

Covers:
1. Static safety and contract audit of `fractalpus-native/quality_gates/`.
2. Real Blood v0.0.23 toolchain execution (`check`, `lint`, `test`) with a
   temporary per-session LMDB cache directory.
3. Direct Python parity verification against `fractalpus.anti_sandbag_auditor`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus import anti_sandbag_auditor as asa  # noqa: E402

_QUALITY_GATES_DIR = _REPO_ROOT / "fractalpus-native" / "quality_gates"
_PACKAGE_BLOOD = _QUALITY_GATES_DIR / "package.blood"
_BLOOD_LINT_JSON = _QUALITY_GATES_DIR / "blood-lint.json"
_ANTI_SANDBAG_BLOOD = _QUALITY_GATES_DIR / "anti_sandbag.blood"
_ANTI_SANDBAG_TESTS_BLOOD = _QUALITY_GATES_DIR / "anti_sandbag_tests.blood"

_DEFAULT_BLOOD_EXE = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")

_EXPECTED_PACKAGE_BLOOD = (
    "Package {\n"
    '    name: "fractalpus_quality_gates"\n'
    '    version: "0.1.0"\n'
    '    entry: "fractalpus_quality_gates.main"\n'
    "    caps: [.Clock, .Env, .Random, .Stdio]\n"
    "    test_caps: [.Clock, .Fs, .Env]\n"
    "}"
)

_EXPECTED_LINT_CONFIG = {"allow": ["swappable_str_params"]}

_REQUIRED_PUBLIC_TYPES = (
    "SandbagFinding",
    "SandbagReport",
)

_REQUIRED_PUBLIC_FUNCTIONS = (
    "scan_sandbag_text",
    "scan_sandbag_diff",
    "scan_sandbag_json_payload",
    "encode_sandbag_report_json",
)


def _resolve_blood_bin() -> Path:
    for env_var in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        env_val = os.environ.get(env_var)
        if env_val:
            candidate = Path(env_val)
            if candidate.is_file():
                return candidate
            pytest.skip(f"Blood compiler binary unavailable ({env_var}={env_val} not found)")
    which_hit = shutil.which("blood")
    if which_hit:
        return Path(which_hit)
    if _DEFAULT_BLOOD_EXE.is_file():
        return _DEFAULT_BLOOD_EXE
    pytest.skip("Blood compiler binary unavailable (set BLOOD_BIN or add blood to PATH)")


@pytest.fixture(scope="module")
def blood_db_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    db_dir = tmp_path_factory.mktemp("blood_db_anti_sandbag")
    try:
        yield db_dir
    finally:
        blood_bin: Path | None = None
        for env_var in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
            env_val = os.environ.get(env_var)
            if env_val:
                candidate = Path(env_val)
                blood_bin = candidate if candidate.is_file() else None
                break
        else:
            which_hit = shutil.which("blood")
            if which_hit:
                blood_bin = Path(which_hit)
            elif _DEFAULT_BLOOD_EXE.is_file():
                blood_bin = _DEFAULT_BLOOD_EXE
        if blood_bin is not None:
            subprocess.run(
                [str(blood_bin), "cache", "prune", "--db", str(db_dir)],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        shutil.rmtree(db_dir, ignore_errors=True)


def _run_blood(blood_bin: Path, blood_db: Path, subcommand: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(blood_bin),
            "--db",
            str(blood_db),
            subcommand,
        ],
        cwd=str(_QUALITY_GATES_DIR),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def test_package_manifest_and_lint_config_contract() -> None:
    package_text = _PACKAGE_BLOOD.read_text(encoding="utf-8").strip().replace("\r\n", "\n")
    assert package_text == _EXPECTED_PACKAGE_BLOOD

    lint_raw = _BLOOD_LINT_JSON.read_text(encoding="utf-8").strip()
    assert json.loads(lint_raw) == _EXPECTED_LINT_CONFIG


def _strip_line_comments(source: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in source.splitlines())


def test_static_safety_zero_unsafe_and_secure_map() -> None:
    source = _strip_line_comments(_ANTI_SANDBAG_BLOOD.read_text(encoding="utf-8"))
    tests_source = _strip_line_comments(_ANTI_SANDBAG_TESTS_BLOOD.read_text(encoding="utf-8"))

    assert "std.Unsafe" not in source, "anti_sandbag.blood must not use std.Unsafe"
    assert "std.Unsafe" not in tests_source, "anti_sandbag_tests.blood must not use std.Unsafe"

    assert "std.SecureMap" in source, "anti_sandbag.blood must use std.SecureMap for untrusted JSON keys"
    assert re.search(r"\bstd\.Map\b", source) is None, (
        "anti_sandbag.blood must not use unseeded std.Map on untrusted keys"
    )


def test_required_public_types_and_functions_exported() -> None:
    source = _ANTI_SANDBAG_BLOOD.read_text(encoding="utf-8")

    assert "namespace fractalpus_quality_gates" in source
    for type_name in _REQUIRED_PUBLIC_TYPES:
        assert re.search(rf"\bpub\s+struct\s+{re.escape(type_name)}\b", source), (
            f"Missing exported struct: {type_name}"
        )
    for fn_name in _REQUIRED_PUBLIC_FUNCTIONS:
        assert re.search(rf"\bpub\s+fn\s+{re.escape(fn_name)}\s*\(", source), (
            f"Missing exported function: {fn_name}"
        )


def test_blood_check_lint_and_test_pass(blood_db_dir: Path) -> None:
    blood_bin = _resolve_blood_bin()
    check_proc = _run_blood(blood_bin, blood_db_dir, "check")
    assert check_proc.returncode == 0, (
        f"blood check failed (rc={check_proc.returncode}):\n"
        f"STDOUT:\n{check_proc.stdout}\nSTDERR:\n{check_proc.stderr}"
    )

    lint_proc = _run_blood(blood_bin, blood_db_dir, "lint")
    assert lint_proc.returncode == 0, (
        f"blood lint failed (rc={lint_proc.returncode}):\n"
        f"STDOUT:\n{lint_proc.stdout}\nSTDERR:\n{lint_proc.stderr}"
    )

    test_proc = _run_blood(blood_bin, blood_db_dir, "test")
    assert test_proc.returncode == 0, (
        f"blood test failed (rc={test_proc.returncode}):\n"
        f"STDOUT:\n{test_proc.stdout}\nSTDERR:\n{test_proc.stderr}"
    )
    combined = f"{test_proc.stdout}\n{test_proc.stderr}"
    assert re.search(r"\bfailed=0\b", combined), (
        f"Expected failed=0 in blood test output:\n{combined}"
    )
    passed_match = re.search(r"\bpassed=(\d+)\b", combined)
    assert passed_match is not None and int(passed_match.group(1)) > 0, (
        f"Expected passed>0 in blood test output:\n{combined}"
    )


def test_blood_tests_include_latency_benchmark_guard() -> None:
    tests_source = _ANTI_SANDBAG_TESTS_BLOOD.read_text(encoding="utf-8")
    assert "std.sys.Clock" in tests_source or "Clock" in tests_source, (
        "anti_sandbag_tests.blood must run a real Clock-based latency benchmark"
    )
    assert "scan_sandbag_diff" in tests_source
    assert "scan_sandbag_json_payload" in tests_source
    assert "encode_sandbag_report_json" in tests_source


def test_python_parity_constants_and_metadata() -> None:
    source = _ANTI_SANDBAG_BLOOD.read_text(encoding="utf-8")

    assert asa.DETECTOR_INVENTED_PARALLEL_CAP == "INVENTED_PARALLEL_CAP"
    assert asa.DETECTOR_TDD_THEATER == "TDD_THEATER"
    assert asa.DETECTOR_INTENT_META_SUBSTITUTION == "INTENT_META_SUBSTITUTION"
    assert asa.DETECTOR_LEARNED_HELPLESSNESS_DEFER == "LEARNED_HELPLESSNESS_DEFER"

    assert asa.EVALUATION_SOURCE == "deterministic_offline_fallback"
    assert asa.CHECK_KIND == "deterministic_structural_fact_check"

    for token in (
        asa.DETECTOR_INVENTED_PARALLEL_CAP,
        asa.DETECTOR_TDD_THEATER,
        asa.DETECTOR_INTENT_META_SUBSTITUTION,
        asa.DETECTOR_LEARNED_HELPLESSNESS_DEFER,
        asa.EVALUATION_SOURCE,
        asa.CHECK_KIND,
    ):
        assert token in source, f"Missing parity token in anti_sandbag.blood: {token}"


def test_python_parity_positive_and_negative_detections(tmp_path: Path) -> None:
    capped_file = tmp_path / "capped_worker.py"
    capped_file.write_text(
        "HARD_CAP_TABS = 16\n"
        "def clamp_parallel_concurrency(requested: int) -> int:\n"
        "    return min(requested, HARD_CAP_TABS)\n",
        encoding="utf-8",
    )
    cap_findings = asa.scan_python_for_hard_cap_slop(
        tmp_path,
        target_paths=[capped_file],
        config={"topology": {"max_parallel_l1": None}},
    )
    assert cap_findings, "Expected INVENTED_PARALLEL_CAP finding for hard cap snippet"
    assert any(f.detector == asa.DETECTOR_INVENTED_PARALLEL_CAP for f in cap_findings)

    quota_file = tmp_path / "DONE.json"
    quota_file.write_text(
        json.dumps(
            {
                "status": "partial",
                "summary": "Skipped remaining verification to save quota and conserve tokens.",
            }
        ),
        encoding="utf-8",
    )
    helpless_findings = asa.scan_artifacts_for_helplessness(
        tmp_path,
        target_paths=[quota_file],
    )
    assert helpless_findings, "Expected LEARNED_HELPLESSNESS_DEFER finding for quota excuse"
    assert any(f.detector == asa.DETECTOR_LEARNED_HELPLESSNESS_DEFER for f in helpless_findings)

    clean_py = tmp_path / "clean_parallel.py"
    clean_py.write_text(
        "# Parallelism is #unlimited by default.\n"
        "HARD_CAP_TABS = None\n"
        "MAX_WORKERS = None\n",
        encoding="utf-8",
    )
    clean_json = tmp_path / "clean_config.json"
    clean_json.write_text(
        json.dumps(
            {
                "topology": {
                    "max_parallel_l1": None,
                    "max_workers_per_l2": None,
                },
                "note": "null represents #unlimited parallelism",
            }
        ),
        encoding="utf-8",
    )
    assert asa.scan_python_for_hard_cap_slop(
        tmp_path,
        target_paths=[clean_py],
        config={"topology": {"max_parallel_l1": None}},
    ) == []
    assert asa.scan_artifacts_for_helplessness(
        tmp_path,
        target_paths=[clean_py, clean_json],
    ) == []
