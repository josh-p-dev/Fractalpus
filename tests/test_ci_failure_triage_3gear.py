"""Behavioral unit and contract tests for 3-Gear CI Failure Triage."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest

from scripts import ci_failure_triage as triage

REPO_ROOT = Path(__file__).resolve().parent.parent
TRIAGE_SCRIPT_PATH = REPO_ROOT / "scripts" / "ci_failure_triage.py"


def _make_fake_s1(
    *,
    family_id: str = "test_regression",
    failure_class: str = "test_regression",
    confidence: float = 0.92,
    jev_call_id: str = "jev-call-12345",
    jev_model: str = "test-jev-model",
) -> Any:
    def _s1(s0_facts: dict[str, Any]) -> dict[str, Any]:
        return {
            "family_id": family_id,
            "failure_class": failure_class,
            "confidence": confidence,
            "reason": f"S1 classified {family_id}",
            "jev_call_id": jev_call_id,
            "jev_model": jev_model,
        }

    return _s1


def _make_fake_s2(
    *,
    root_cause_summary: str = "Assertion failed due to mismatched return payload.",
    fix_prescription: str = "Normalize return payload keys before asserting equality.",
    target_files: list[str] | None = None,
    verification_command: str = "pytest tests/test_sample.py -q",
    openrouter_model: str = "test-openrouter-model:floor",
    s2_cache_hit: bool = True,
    s2_exploration_turns: int = 2,
    s2_tool_calls: list[dict[str, Any]] | None = None,
    s2_context_chars: int = 4096,
    s2_context_files: list[str] | None = None,
) -> Any:
    def _s2(
        s0_facts: dict[str, Any],
        s1_verdict: dict[str, Any],
        *,
        repo_root: Path | None = None,
        max_exploration_turns: int | None = None,
    ) -> dict[str, Any]:
        return {
            "root_cause_summary": root_cause_summary,
            "fix_prescription": fix_prescription,
            "target_files": target_files if target_files is not None else ["fractalpus/sample.py"],
            "verification_command": verification_command,
            "confidence": 0.91,
            "openrouter_model": openrouter_model,
            "s2_cache_hit": s2_cache_hit,
            "s2_exploration_turns": s2_exploration_turns,
            "s2_tool_calls": (
                s2_tool_calls
                if s2_tool_calls is not None
                else [{"tool": "read_file", "args": {"path": "fractalpus/sample.py"}, "output_chars": 120}]
            ),
            "s2_context_chars": s2_context_chars,
            "s2_context_files": (
                s2_context_files if s2_context_files is not None else ["fractalpus/sample.py", "pyproject.toml"]
            ),
        }

    return _s2


def _live_api_keys_configured() -> bool:
    """Return True only when both hosted Jev and OpenRouter API keys are configured."""
    try:
        from fractalpus.intel.openrouter_client import OpenRouterClient
    except Exception:
        return False

    try:
        or_client = OpenRouterClient(auto_provider_routing=True, fail_open=True)
        has_or = bool(or_client.has_api_key())
    except Exception:
        return False

    if not has_or:
        return False

    try:
        import os

        if any(os.environ.get(k, "").strip() for k in ("JEV_API_KEY", "TYPESAFE_API_KEY")):
            return True
        from fractalpus import jev_adapter as _ja

        has_key_fn = getattr(_ja, "has_api_key", None)
        if callable(has_key_fn):
            return bool(has_key_fn())
    except Exception:
        return False

    return False


# ---------------------------------------------------------------------------
# 1. SmartScript DAG contract
# ---------------------------------------------------------------------------


def test_smartscript_dag_contract() -> None:
    spec = triage.load_smartscript_spec(REPO_ROOT)

    assert spec["schema_version"] == "smartscript.v2"
    assert spec["metadata"]["extends"] == "base-3gear-core"

    node_ids = {node["id"] for node in spec["nodes"]}
    assert {
        "s0_extract_facts",
        "s1_jev_classify",
        "s2_openrouter_synthesize",
        "s0_build_report",
    }.issubset(node_ids)

    s2_node = next(node for node in spec["nodes"] if node["id"] == "s2_openrouter_synthesize")
    tool_names = {tool["name"] for tool in s2_node["readonly_tools"]}
    assert {"read_file", "search_code", "list_files", "git_log"}.issubset(tool_names)

    safety = spec["safety_rails"]
    assert safety["path_jail"] == "repo_root"
    assert safety["no_invented_caps"] is True


# ---------------------------------------------------------------------------
# 2. Regex collapse eliminated & no hardcoded model slug literals
# ---------------------------------------------------------------------------


def test_no_semantic_regex_monolith_or_hardcoded_model_slugs() -> None:
    src = TRIAGE_SCRIPT_PATH.read_text(encoding="utf-8")

    forbidden_symbols = (
        "_FAMILY_HIGH_PRECISION_RULES",
        "_CHECK_NAME_FAMILY_RULES",
        "_CLASSIFICATION_RULES",
        "_BARE_SCRIPTS_FALLBACK_RE",
        "_WHEEL_PACKAGING_FALLBACK_RE",
    )
    for sym in forbidden_symbols:
        assert not hasattr(triage, sym), f"Unexpected legacy semantic rule symbol: {sym}"
        assert sym not in src, f"Unexpected legacy semantic rule symbol in source: {sym}"

    compile_count = len(re.findall(r"\bre\.compile\(", src))
    assert compile_count <= 15, f"Expected <= 15 re.compile() calls, found {compile_count}"

    for literal in ('"jev-1.16.0"', '"deepseek/deepseek-v4.1-flash-1214"'):
        assert literal not in src, f"Hardcoded model slug literal found: {literal}"


# ---------------------------------------------------------------------------
# 3. Deterministic S0 invariants preserved
# ---------------------------------------------------------------------------


def test_extract_anchors_deduplicates_traceback_and_path_line() -> None:
    log = (
        '  File "scripts\\foo.py", line 42, in bar\n'
        '  File "scripts/foo.py", line 42, in bar\n'
        "tests/test_bar.py:19: AssertionError\n"
        "tests/test_bar.py:19: duplicate line\n"
        "fractalpus/core.py:105: ValueError\n"
    )
    anchors = triage.extract_anchors(log)
    assert anchors == [
        "scripts/foo.py:42",
        "tests/test_bar.py:19",
        "fractalpus/core.py:105",
    ]


def test_parse_pytest_failures_extracts_nodeids_hints_and_repro() -> None:
    log = """
================================== FAILURES ===================================
_______________________________ test_alpha ____________________________________
    def test_alpha():
>       assert 1 == 2
E       AssertionError: assert 1 == 2
=========================== short test summary info ===========================
FAILED tests/test_sample.py::test_alpha - AssertionError: assert 1 == 2
FAILED tests/test_sample.py::test_beta
"""
    parsed = triage.parse_pytest_failures(log)
    assert parsed["failure_count"] == 2
    assert parsed["nodeids"] == ["tests/test_sample.py::test_alpha", "tests/test_sample.py::test_beta"]

    first = parsed["failures"][0]
    assert first["nodeid"] == "tests/test_sample.py::test_alpha"
    assert first["summary"] == "AssertionError: assert 1 == 2"
    assert any("AssertionError: assert 1 == 2" in h for h in first["hints"])
    assert first["repro_command"] == "pytest tests/test_sample.py::test_alpha -q"


def test_compute_fingerprint_normalizes_hex_and_line_numbers() -> None:
    fp1 = triage.compute_fingerprint(
        "Object at 0x7fff1234abcd failed at line 42 (foo.py:42)",
        file_globs=["foo.py"],
        tools=["pytest"],
        symbols=["ValueError"],
    )
    fp2 = triage.compute_fingerprint(
        "Object at 0xdeadbeef0000 failed at line 99 (foo.py:99)",
        file_globs=["foo.py"],
        tools=["pytest"],
        symbols=["ValueError"],
    )
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", fp1)
    assert fp1 == fp2


def test_compute_falsifying_receipt_is_deterministic_sha256() -> None:
    r1 = triage.compute_falsifying_receipt("FAILED tests/a.py::test_x\nE  boom")
    r2 = triage.compute_falsifying_receipt("FAILED tests/a.py::test_x   E boom")
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", r1)
    assert r1 == r2


def test_ingest_failure_to_graveyard_writes_jsonl_and_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Isolate test to tmp_path/.ops (avoid graveyard_graph writing to shared ops root).
    monkeypatch.setattr(triage, "_load_graveyard_graph_module", lambda: None)

    raw = "FAILED tests/test_demo.py::test_boom - AssertionError: bad\n"
    result = {
        "failure_class": "test_regression",
        "anchors": ["tests/test_demo.py:12"],
        "evidence_snippet": "AssertionError: bad",
        "reason": "Demo failure",
        "verification_command": "pytest tests/test_demo.py",
    }
    ingestion = triage.ingest_failure_to_graveyard(result, raw, tmp_path)

    gy_path = tmp_path / ".ops" / "graveyard.jsonl"
    idx_path = tmp_path / ".ops" / "graveyard_scars_index.json"
    assert gy_path.is_file()
    assert idx_path.is_file()
    assert ingestion["index_compiled"] is True
    assert ingestion["hit_count"] == 1

    lines = [json.loads(line) for line in gy_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["scar_id"] == ingestion["scar_id"]

    index_data = json.loads(idx_path.read_text(encoding="utf-8"))
    assert index_data["active_count"] >= 1


def test_record_friction_family_occurrence_deduplicates(tmp_path: Path) -> None:
    occ = {
        "family_id": "lint_hygiene",
        "pr_number": 123,
        "head_sha": "abc123def",
        "branch": "feat/demo",
        "check_name": "ruff",
        "anchors": ["scripts/demo.py:10"],
        "symptom": "E501 line too long",
    }
    first = triage.record_friction_family_occurrence(tmp_path, occ)
    second = triage.record_friction_family_occurrence(tmp_path, occ)

    assert first["recorded"] is True
    assert first["deduplicated"] is False
    assert second["recorded"] is False
    assert second["deduplicated"] is True


def test_synthesize_systemic_cure_proposals_aggregates_window(tmp_path: Path) -> None:
    now_ts = 1_800_000_000.0

    def _iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    triage.record_friction_family_occurrence(
        tmp_path,
        {
            "family_id": "timeout_flake",
            "pr_number": 10,
            "head_sha": "sha1",
            "branch": "b1",
            "check_name": "pytest",
            "anchors": ["tests/test_a.py:1"],
            "observed_utc": _iso(now_ts - 600),
        },
    )
    triage.record_friction_family_occurrence(
        tmp_path,
        {
            "family_id": "timeout_flake",
            "pr_number": 11,
            "head_sha": "sha2",
            "branch": "b2",
            "check_name": "pytest",
            "anchors": ["tests/test_b.py:2"],
            "observed_utc": _iso(now_ts - 300),
        },
    )
    triage.record_friction_family_occurrence(
        tmp_path,
        {
            "family_id": "timeout_flake",
            "pr_number": 12,
            "head_sha": "sha3",
            "branch": "b3",
            "check_name": "pytest",
            "anchors": ["tests/test_c.py:3"],
            "observed_utc": _iso(now_ts - (48 * 3600)),
        },
    )

    proposals = triage.synthesize_systemic_cure_proposals(
        tmp_path, min_occurrences=2, window_hours=24.0, now_ts=now_ts
    )
    assert len(proposals) == 1
    prop = proposals[0]
    assert prop["family_id"] == "timeout_flake"
    assert prop["occurrence_count"] == 2
    assert prop["affected_prs"] == [10, 11]
    assert prop["systemic_cure_needed"] is True


# ---------------------------------------------------------------------------
# 4. 3-Gear delegation & receipts
# ---------------------------------------------------------------------------


def test_classify_failure_3gear_propagates_all_receipts() -> None:
    log = (
        '  File "tests/test_sample.py", line 14, in test_eq\n'
        "E       AssertionError: expected ok\n"
        "FAILED tests/test_sample.py::test_eq - AssertionError: expected ok\n"
    )
    result = triage.classify_failure(
        log,
        s1_classifier=_make_fake_s1(family_id="test_regression", failure_class="test_regression"),
        s2_synthesizer=_make_fake_s2(),
    )

    assert result["engine"] == "3gear_s0_s1_s2"
    assert result["family_id"] == "test_regression"
    assert result["failure_class"] == "test_regression"
    assert result["jev_call_id"] == "jev-call-12345"
    assert result["jev_model"] == "test-jev-model"
    assert result["openrouter_model"] == "test-openrouter-model:floor"
    assert result["s2_cache_hit"] is True
    assert result["s2_exploration_turns"] == 2
    assert len(result["s2_tool_calls"]) == 1
    assert result["s2_context_chars"] == 4096
    assert result["s2_context_files"] == ["fractalpus/sample.py", "pyproject.toml"]
    assert "Normalize return payload keys" in result["fix_prescription"]


def test_classify_failure_family_3gear_delegation() -> None:
    log = "ModuleNotFoundError: No module named 'missing_pkg'\n"
    result = triage.classify_failure_family(
        log,
        check_name="wheel-smoke",
        s1_classifier=_make_fake_s1(family_id="missing_wheel_package", failure_class="module_not_found"),
        s2_synthesizer=_make_fake_s2(fix_prescription="Add package to pyproject.toml"),
    )
    assert result["engine"] == "3gear_s0_s1_s2"
    assert result["family_id"] == "missing_wheel_package"
    assert result["jev_call_id"] == "jev-call-12345"
    assert result["cure_template"]["recommended_permanent_fix"] == "Add package to pyproject.toml"


def test_classify_failure_offline_skips_semantic_regex_classification() -> None:
    # Deliberately looks like an OSS-Shield/lint/timeout failure — offline must NOT regex-classify it.
    log = "ModuleNotFoundError: No module named 'scripts.secret_thing'\nPI-001 OSS-Shield violation\n"
    result = triage.classify_failure(log, offline=True)

    assert result["engine"] == "s0_offline"
    assert result["failure_class"] == "unknown"
    assert result["family_id"] == "unknown"
    assert result["jev_call_id"] is None
    assert result["openrouter_model"] is None


def test_format_markdown_renders_key_sections() -> None:
    result = triage.classify_failure(
        '  File "tests/test_sample.py", line 14, in test_eq\nE AssertionError: boom\n',
        s1_classifier=_make_fake_s1(),
        s2_synthesizer=_make_fake_s2(),
    )
    md = triage.format_markdown(result)
    assert "3gear_s0_s1_s2" in md
    assert "test_regression" in md
    assert "tests/test_sample.py:14" in md
    assert result["verification_command"] in md
    assert result["sniper_brief"]["launch_command"] in md
    assert "## S2 Fix Prescription" in md
    assert result["fix_prescription"] in md


def test_triage_pr_failure_runs_3gear_once() -> None:
    calls = {"s1": 0, "s2": 0}

    def _counting_s1(s0_facts: dict[str, Any]) -> dict[str, Any]:
        calls["s1"] += 1
        return _make_fake_s1(family_id="lint_hygiene", failure_class="lint_hygiene")(s0_facts)

    def _counting_s2(
        s0_facts: dict[str, Any],
        s1_verdict: dict[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        calls["s2"] += 1
        return _make_fake_s2(verification_command="ruff check scripts/demo.py")(s0_facts, s1_verdict)

    pr_data = {
        "number": 42,
        "headRefOid": "deadbeef1234",
        "headRefName": "fix/lint",
        "statusCheckRollup": [
            {
                "name": "ruff",
                "conclusion": "FAILURE",
                "title": "Lint failed",
                "summary": "scripts/demo.py:5:1 E501",
            }
        ],
    }
    report = triage.triage_pr_failure(
        pr_data,
        failed_log_text="scripts/demo.py:5:1 E501 line too long\n",
        s1_classifier=_counting_s1,
        s2_synthesizer=_counting_s2,
    )

    assert calls == {"s1": 1, "s2": 1}
    assert report["engine"] == "3gear_s0_s1_s2"
    assert report["pr_number"] == 42
    assert report["family_classification"]["family_id"] == "lint_hygiene"
    assert report["legacy_classification"]["failure_class"] == "lint_hygiene"


# ---------------------------------------------------------------------------
# 5. Path-jailed S2 read-only tools
# ---------------------------------------------------------------------------


def test_readonly_s2_read_file_and_slice(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")

    full = triage._run_readonly_s2_tool(tmp_path, "read_file", {"path": "sample.py"})
    assert full == "line1\nline2\nline3\nline4"

    sliced = triage._run_readonly_s2_tool(
        tmp_path, "read_file", {"path": "sample.py", "start_line": 2, "end_line": 3}
    )
    assert sliced == "line2\nline3"


def test_readonly_s2_read_file_blocks_traversal_and_secrets(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / "id_rsa").write_text("PRIVATE KEY\n", encoding="utf-8")

    trav = triage._run_readonly_s2_tool(tmp_path, "read_file", {"path": "../secret.txt"})
    env_res = triage._run_readonly_s2_tool(tmp_path, "read_file", {"path": ".env"})
    key_res = triage._run_readonly_s2_tool(tmp_path, "read_file", {"path": "id_rsa"})

    assert trav.startswith("error:")
    assert env_res.startswith("error:")
    assert key_res.startswith("error:")


def test_readonly_s2_list_files_excludes_secrets(tmp_path: Path) -> None:
    (tmp_path / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / ".env").write_text("TOKEN=abc\n", encoding="utf-8")
    sub = tmp_path / "pkg"
    sub.mkdir()
    (sub / "mod.py").write_text("y = 2\n", encoding="utf-8")

    listing = triage._run_readonly_s2_tool(tmp_path, "list_files", {"path_prefix": "."})
    entries = listing.splitlines()
    assert "ok.py" in entries
    assert "pkg/mod.py" in entries
    assert ".env" not in entries


def test_readonly_s2_search_code_finds_literal_matches(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "helper.py").write_text("alpha = 1\nNEEDLE_TOKEN = 42\n", encoding="utf-8")

    output = triage._run_readonly_s2_tool(tmp_path, "search_code", {"query": "NEEDLE_TOKEN"})
    assert "scripts/helper.py:2: NEEDLE_TOKEN = 42" in output


def test_readonly_s2_git_log_handles_non_git_and_git_repo(tmp_path: Path) -> None:
    non_git = triage._run_readonly_s2_tool(tmp_path, "git_log", {"limit": 3})
    assert isinstance(non_git, str)
    assert non_git.startswith("error:") or "(no git history)" in non_git

    # Verify real git repo returns commit line when git is available
    git_dir = tmp_path / "repo"
    git_dir.mkdir()
    init = subprocess.run(["git", "init"], cwd=str(git_dir), capture_output=True, text=True, check=False)
    if init.returncode == 0:
        (git_dir / "a.txt").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=str(git_dir), capture_output=True, check=False)
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init commit"],
            cwd=str(git_dir),
            capture_output=True,
            check=False,
        )
        log_out = triage._run_readonly_s2_tool(git_dir, "git_log", {"limit": 3})
        assert "init commit" in log_out


# ---------------------------------------------------------------------------
# 6. CLI (main)
# ---------------------------------------------------------------------------


def test_cli_stdin_offline_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = b"FAILED tests/test_cli.py::test_one - AssertionError: nope\n"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8"))

    rc = triage.main(["--stdin", "--offline", "--format", "json"])
    assert rc == 0

    data = json.loads(capsys.readouterr().out)
    assert data["engine"] == "s0_offline"
    assert data["failure_class"] == "unknown"


def test_cli_stdin_offline_markdown(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = b'  File "tests/test_cli.py", line 7, in test_one\nE AssertionError: nope\n'
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8"))

    rc = triage.main(["--stdin", "--offline", "--format", "markdown"])
    assert rc == 0

    out = capsys.readouterr().out
    assert "s0_offline" in out
    assert "tests/test_cli.py:7" in out
    assert "## Verification" in out


def test_cli_rejects_conflicting_input_file_and_stdin(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    inp = tmp_path / "fail.log"
    inp.write_text("boom\n", encoding="utf-8")

    rc = triage.main([str(inp), "--stdin"])
    assert rc == 2
    assert "not both" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 7. Real live-contract test (skips honestly when API keys are absent)
# ---------------------------------------------------------------------------


def test_live_classify_failure_contract() -> None:
    if not _live_api_keys_configured():
        pytest.skip("live API keys not configured")

    log = (
        '  File "tests/test_sample.py", line 14, in test_sample\n'
        "E       AssertionError: expected 1 == 2\n"
        "FAILED tests/test_sample.py::test_sample - AssertionError: expected 1 == 2\n"
    )
    result = triage.classify_failure(log, mode="live", repo_root=REPO_ROOT)

    assert result["engine"] == "3gear_s0_s1_s2"
    assert isinstance(result.get("jev_call_id"), str) and result["jev_call_id"].strip()
    assert isinstance(result.get("openrouter_model"), str) and result["openrouter_model"].strip()
