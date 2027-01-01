"""Tests for EO-3 #8802 Strangler-Fig extraction of dag_executor & fleet_ops helpers."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import dag_executor, fleet_ops
from fractalpus.smartscripts_cells import dag_and_fleet_helpers as helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
INIT_PATH = REPO_ROOT / "fractalpus" / "smartscripts_cells" / "__init__.py"
DAG_EXECUTOR_PATH = REPO_ROOT / "fractalpus" / "smartscripts" / "dag_executor.py"
FLEET_OPS_PATH = REPO_ROOT / "fractalpus" / "smartscripts" / "fleet_ops.py"

DAG_EXECUTOR_BASELINE_LOC = 3848
FLEET_OPS_BASELINE_LOC = 2935

DAG_EXECUTOR_SYMBOLS: tuple[str, ...] = (
    "EMBEDDED_S2_INPUT_USD_PER_1M",
    "EMBEDDED_S2_OUTPUT_USD_PER_1M",
    "_EMBEDDED_S2_SECRET_PATTERNS",
    "estimate_embedded_s2_cost_usd",
    "_redact_embedded_s2_text",
    "_load_openrouter_api_key",
    "_invoke_callable",
    "_invoke_portal_verb_handler",
    "_extract_portal_verb_params",
    "_extract_g8_verdicts",
    "_evaluate_condition",
    "_emit_smartscript_live_receipt",
    "_MISSING",
    "_normalize_sha256",
    "_resolve_dotted_path",
    "detect_call_graph_cycles",
    "_runner_accepts_child_invoker",
)

FLEET_OPS_SYMBOLS: tuple[str, ...] = (
    "_atomic_write_text",
    "_atomic_write_json",
    "_validate_repo_root",
    "_extract_p0_count",
    "_SAFE_EPHEMERAL_ROOT_FILES",
    "_SAFE_EPHEMERAL_CACHE_DIRS",
    "_is_safe_ephemeral_worktree_path",
    "_classify_worktree_dirty_entries",
    "_norm_rel_test_path",
    "_is_changed_test_file",
    "_PYTEST_SCAN_SKIP_DIRS",
    "_WINDOWS_VALID_EXEC_EXTS",
    "_ISOLATED_PYTEST_RUNNER_CODE",
    "_PYTEST_PYTHONPATH_RE",
    "_is_within_path",
    "_is_in_consumer_venv",
    "_is_valid_executable_file",
    "_has_python_tests",
    "_has_installed_pytest",
    "_consumer_configures_pytest_pythonpath",
    "_resolve_external_pytest_bin",
    "_PRE_PR_MIN_TIMEOUT_S",
    "_PRE_PR_MAX_TIMEOUT_S",
    "_compute_pre_pr_timeout_s",
    "_is_python_or_packaging_path",
)


def test_smartscripts_cells_init_exact_one_line() -> None:
    expected = '"""Modular cell package extracted from fractalpus.smartscripts."""\n'
    raw = INIT_PATH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert raw.decode("utf-8") == expected


def test_zero_circular_imports_in_fresh_subprocess() -> None:
    standalone_code = (
        "import sys, fractalpus.smartscripts_cells.dag_and_fleet_helpers; "
        "assert 'fractalpus.smartscripts.dag_executor' not in sys.modules; "
        "assert 'fractalpus.smartscripts.fleet_ops' not in sys.modules"
    )
    proc_standalone = subprocess.run(
        [sys.executable, "-B", "-c", standalone_code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_standalone.returncode == 0, proc_standalone.stderr

    modules_code = "import fractalpus.smartscripts.dag_executor, fractalpus.smartscripts.fleet_ops"
    proc_modules = subprocess.run(
        [sys.executable, "-B", "-c", modules_code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_modules.returncode == 0, proc_modules.stderr


@pytest.mark.parametrize("name", DAG_EXECUTOR_SYMBOLS)
def test_dag_executor_reexports_identity(name: str) -> None:
    assert getattr(dag_executor, name) is getattr(helpers, name)


@pytest.mark.parametrize("name", FLEET_OPS_SYMBOLS)
def test_fleet_ops_reexports_identity(name: str) -> None:
    assert getattr(fleet_ops, name) is getattr(helpers, name)


def test_reexport_symbol_counts() -> None:
    assert len(DAG_EXECUTOR_SYMBOLS) >= 1
    assert len(FLEET_OPS_SYMBOLS) >= 1
    assert len(set(DAG_EXECUTOR_SYMBOLS)) == len(DAG_EXECUTOR_SYMBOLS)
    assert len(set(FLEET_OPS_SYMBOLS)) == len(FLEET_OPS_SYMBOLS)
    assert set(DAG_EXECUTOR_SYMBOLS).isdisjoint(FLEET_OPS_SYMBOLS)


def test_estimate_embedded_s2_cost_usd() -> None:
    assert helpers.estimate_embedded_s2_cost_usd(1_000_000, 1_000_000) == pytest.approx(0.12)
    assert helpers.estimate_embedded_s2_cost_usd(500_000, 0) == pytest.approx(0.01)
    assert helpers.estimate_embedded_s2_cost_usd(1_000_000, 1_000_000, cache_hit=True) == 0.0
    assert helpers.estimate_embedded_s2_cost_usd(-500, -100) == 0.0


def test_redact_embedded_s2_text() -> None:
    sk_token = "sk" + "-" + "AbCdEf1234567890"
    aiza_token = "AIza" + "0123456789abcdefXYZ"
    ghp_token = "ghp" + "_" + "1234567890abcdef1234"
    pat_token = "github" + "_pat_" + "1234567890abcdef_xyz"
    bearer_val = "eyJhbGciOiJIUzI1NiJ9"
    sample = f"a={sk_token} b={aiza_token} c={ghp_token} d={pat_token} Bearer {bearer_val}"
    redacted = helpers._redact_embedded_s2_text(sample)
    for secret in (sk_token, aiza_token, ghp_token, pat_token, bearer_val):
        assert secret not in redacted
    assert "Bearer REDACTED" in redacted
    assert redacted.count("REDACTED") >= 5


def test_extract_g8_verdicts() -> None:
    assert helpers._extract_g8_verdicts("not-a-mapping") == []
    assert helpers._extract_g8_verdicts({"g8_verdict": "PROCEED", "verdict": "bogus"}) == ["proceed"]
    payload = {"g8_verdict": "Hold", "verdict": "escalate", "verdicts": ["revise", "INVALID", 123]}
    assert helpers._extract_g8_verdicts(payload) == ["hold", "escalate", "revise"]


def test_normalize_sha256() -> None:
    digest = "A" * 64
    assert helpers._normalize_sha256(f"SHA256:{digest}  ") == "a" * 64
    assert helpers._normalize_sha256(f"  {digest}") == "a" * 64
    assert helpers._normalize_sha256("") == ""


def test_resolve_dotted_path() -> None:
    ctx = {"node": {"items": [{"score": 0.9}, {"score": 0.4}]}}
    assert helpers._resolve_dotted_path("node.items.0.score", ctx) == 0.9
    assert helpers._resolve_dotted_path("node.items.5.score", ctx) is helpers._MISSING
    assert helpers._resolve_dotted_path("node.missing", ctx) is helpers._MISSING


def test_detect_call_graph_cycles() -> None:
    assert helpers.detect_call_graph_cycles({"a": ["b"], "b": ["c"], "c": []}) == []
    cycles = helpers.detect_call_graph_cycles({"b": ["c"], "c": ["a"], "a": ["b"], "d": []})
    assert cycles == [("a", "b", "c", "a")]


def test_runner_accepts_child_invoker() -> None:
    assert helpers._runner_accepts_child_invoker(lambda a, b: (a, b)) is True
    assert helpers._runner_accepts_child_invoker(lambda *args: args) is True
    assert helpers._runner_accepts_child_invoker(lambda a: a) is False
    assert helpers._runner_accepts_child_invoker(lambda: None) is False


def test_evaluate_condition() -> None:
    assert helpers._evaluate_condition(lambda c, o: c["k"] + o["v"], {"k": 2}, {"v": 3}) == 5
    assert helpers._evaluate_condition(lambda c: c["ok"], {"ok": True}, {}) is True
    assert helpers._evaluate_condition("flag", {"flag": False}, {"flag": True}) is False
    assert helpers._evaluate_condition("out", {}, {"out": "ready"}) == "ready"
    assert helpers._evaluate_condition("literal", {}, {}) == "literal"
    assert helpers._evaluate_condition(42, {}, {}) == 42


def test_invoke_callable_and_portal_verb_helpers() -> None:
    assert helpers._invoke_callable(lambda ctx: ctx["n"] * 2, {"n": 4}) == 8
    assert helpers._invoke_callable(lambda: "zero-arg", {"n": 4}) == "zero-arg"

    assert helpers._invoke_portal_verb_handler(lambda p, c: (p["x"], c["y"]), {"x": 1}, {"y": 2}) == (1, 2)
    assert helpers._invoke_portal_verb_handler(lambda p: p["x"] + 10, {"x": 1}, {"y": 2}) == 11
    assert helpers._invoke_portal_verb_handler(lambda: "no-params", {"x": 1}, {"y": 2}) == "no-params"
    assert helpers._invoke_portal_verb_handler(lambda *a: len(a), {"x": 1}, {"y": 2}) == 2

    spec: dict[str, Any] = {
        "inputs": {"a": 1, "b": 2},
        "input_bindings": {"b": 20},
        "params": {"c": 3},
        "ignored": {"d": 4},
    }
    assert helpers._extract_portal_verb_params(spec) == {"a": 1, "b": 20, "c": 3}


def test_emit_smartscript_live_receipt(tmp_path: Path) -> None:
    out_path = helpers._emit_smartscript_live_receipt(
        script_id="fleet.verify",
        status="ok",
        cost_usd=0.0025,
        tokens_used=123,
        native_blood=True,
        elapsed_ms=12.34567,
        timestamp_utc="2027-01-01T00:00:00+00:00",
        store_dir=tmp_path / "receipts",
    )
    assert out_path is not None
    assert out_path.is_file()
    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["script_id"] == "fleet.verify"
    assert row["status"] == "ok"
    assert row["cost_usd"] == 0.0025
    assert row["tokens_used"] == 123
    assert row["native_blood"] is True
    assert row["elapsed_ms"] == 12.3457
    assert row["dry_run"] is False
    assert row["timestamp_utc"] == "2027-01-01T00:00:00+00:00"


def test_atomic_write_text_and_json(tmp_path: Path) -> None:
    text_path = tmp_path / "nested" / "sample.txt"
    helpers._atomic_write_text(text_path, "hello world\n")
    assert text_path.read_text(encoding="utf-8") == "hello world\n"

    json_path = tmp_path / "nested" / "data.json"
    helpers._atomic_write_json(json_path, {"b": 2, "a": 1})
    assert json_path.read_text(encoding="utf-8") == '{\n  "a": 1,\n  "b": 2\n}\n'


def test_validate_repo_root(tmp_path: Path) -> None:
    root, err = helpers._validate_repo_root(str(tmp_path))
    assert root == tmp_path
    assert err is None

    missing_root, missing_err = helpers._validate_repo_root(str(tmp_path / "does_not_exist"))
    assert missing_root is None
    assert missing_err is not None and missing_err["exit_code"] == 1

    bad_root, bad_err = helpers._validate_repo_root(123)
    assert bad_root is None
    assert bad_err is not None and bad_err["exit_code"] == 1


def test_extract_p0_count() -> None:
    assert helpers._extract_p0_count({"p0_count": 0, "summary": {"by_severity": {"P0": 0}}}) == (0, None)
    assert helpers._extract_p0_count({"summary": {"by_severity": {"P0": 2}}}) == (2, None)
    count, conflict_err = helpers._extract_p0_count({"p0_count": 1, "summary": {"by_severity": {"P0": 3}}})
    assert count is None and conflict_err is not None and "conflicting" in conflict_err
    missing, missing_err = helpers._extract_p0_count({})
    assert missing is None and missing_err is not None
    rejected, bool_err = helpers._extract_p0_count({"p0_count": True})
    assert rejected is None and bool_err is not None


def test_worktree_ephemeral_classification() -> None:
    assert helpers._is_safe_ephemeral_worktree_path("DONE.json") is True
    assert helpers._is_safe_ephemeral_worktree_path(".ops/runtime/state.json") is True
    assert helpers._is_safe_ephemeral_worktree_path("src/__pycache__/mod.pyc") is True
    assert helpers._is_safe_ephemeral_worktree_path("src/app.py") is False
    assert helpers._is_safe_ephemeral_worktree_path("") is False

    status_output = (
        "?? DONE.json\n"
        "?? .ops/trace.log\n"
        "?? tests/.pytest_cache/v/cache\n"
        "?? src/new_file.py\n"
        " M fractalpus/smartscripts/fleet_ops.py"
    )
    safe, unsafe = helpers._classify_worktree_dirty_entries(status_output)
    assert safe == ["DONE.json", ".ops/trace.log", "tests/.pytest_cache/v/cache"]
    assert unsafe == ["?? src/new_file.py", " M fractalpus/smartscripts/fleet_ops.py"]


def test_path_and_timeout_helpers() -> None:
    assert helpers._norm_rel_test_path("./tests\\test_alpha.py") == "tests/test_alpha.py"
    assert helpers._is_changed_test_file("tests/test_alpha.py") is True
    assert helpers._is_changed_test_file("tests/sub/alpha_test.py") is True
    assert helpers._is_changed_test_file("tests/fixtures/test_fake.py") is False
    assert helpers._is_changed_test_file("src/test_alpha.py") is False

    t_low = helpers._compute_pre_pr_timeout_s(1)
    t_high = helpers._compute_pre_pr_timeout_s(10_000)
    assert t_low >= helpers._PRE_PR_MIN_TIMEOUT_S
    assert t_high == helpers._PRE_PR_MAX_TIMEOUT_S

    assert helpers._is_python_or_packaging_path("src/module.py") is True
    assert helpers._is_python_or_packaging_path("stubs/mod.pyi") is True
    assert helpers._is_python_or_packaging_path("./pyproject.toml") is True
    assert helpers._is_python_or_packaging_path("requirements-dev.txt") is True
    # Pre-existing behavior: lstrip("./") strips the leading "." from ".github/workflows/ci.yml".
    assert helpers._is_python_or_packaging_path(".github/workflows/ci.yml") is False
    assert helpers._is_python_or_packaging_path("docs/README.md") is False


def test_monolith_loc_reduction_vs_baseline() -> None:
    dag_loc = len(DAG_EXECUTOR_PATH.read_text(encoding="utf-8").splitlines())
    fleet_loc = len(FLEET_OPS_PATH.read_text(encoding="utf-8").splitlines())
    combined_reduction = (DAG_EXECUTOR_BASELINE_LOC - dag_loc) + (FLEET_OPS_BASELINE_LOC - fleet_loc)
    assert dag_loc < DAG_EXECUTOR_BASELINE_LOC
    assert fleet_loc < FLEET_OPS_BASELINE_LOC
    assert combined_reduction >= 200


def test_dag_executor_verify_live_entrypoint(capsys: pytest.CaptureFixture[str]) -> None:
    rc = dag_executor.main(["--verify-live"])
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["checks"]
    assert all(payload["checks"].values())
    assert payload["receipt"]["wave_count"] >= 3

