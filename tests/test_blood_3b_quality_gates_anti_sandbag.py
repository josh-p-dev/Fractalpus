"""Lane 3B L2-1 verification suite for native Blood anti-sandbagging quality gates.

Covers:
1. Static safety and contract audit of `fractalpus-native/quality_gates/`.
2. Direct Python parity verification against `fractalpus.anti_sandbag_auditor`.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys

from test_blood_3b_quality_gates_toolchain import release_binary as release_binary, run_gate

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus import anti_sandbag_auditor as asa  # noqa: E402

_QUALITY_GATES_DIR = _REPO_ROOT / "fractalpus-native" / "quality_gates"
_PACKAGE_BLOOD = _QUALITY_GATES_DIR / "package.blood"
_BLOOD_LINT_JSON = _QUALITY_GATES_DIR / "blood-lint.json"
_ANTI_SANDBAG_BLOOD = _QUALITY_GATES_DIR / "anti_sandbag.blood"
_ANTI_SANDBAG_TESTS_BLOOD = _QUALITY_GATES_DIR / "anti_sandbag_tests.blood"

_EXPECTED_PACKAGE_BLOOD = (
    "Package {\n"
    '    name: "fractalpus_quality_gates"\n'
    '    version: "0.1.0"\n'
    '    entry: "fractalpus_quality_gates.main"\n'
    "    caps: [.Clock, .Env, .Fs, .Random, .Stdio]\n"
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


def test_python_parity_positive_and_negative_detections(tmp_path: Path, release_binary: Path) -> None:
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

    for path, expected in [(capped_file, False), (quota_file, False), (clean_py, True), (clean_json, True)]:
        report = run_gate(release_binary, "anti-sandbag", {
            "file_path": path.name, "content": path.read_text(encoding="utf-8"),
        })
        assert report["passed"] is expected, path


def test_cli_rejects_malformed_sandbag_input(release_binary: Path) -> None:
    for raw in ("{bad", "", "null", "[]", '{"content": "ok"} garbage'):
        report = run_gate(release_binary, "anti-sandbag", raw)
        assert report["passed"] is False, raw
        assert report["error"] == "invalid_json"


def test_cli_hardcoded_plugin_count(release_binary: Path) -> None:
    source = "def test_plugins():\n    assert len(plugins) == 7\n"
    report = run_gate(release_binary, "anti-sandbag", {
        "file_path": "tests/test_plugins.py", "content": source,
    })
    assert report["passed"] is False
    assert any(f["detector"] == "TDD_THEATER" and f["line"] == 2 for f in report["findings"])


def test_cli_ordinary_mock_import(release_binary: Path) -> None:
    report = run_gate(release_binary, "anti-sandbag", {
        "file_path": "tests/test_plugins.py", "content": "from unittest.mock import MagicMock\n",
    })
    assert report["passed"] is True
    assert report["findings"] == []
