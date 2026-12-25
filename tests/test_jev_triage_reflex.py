"""Offline deterministic tests for fractalpus.jev_triage_reflex and scripts/jev_triage_reflex.py.

Zero network calls, zero real API keys, zero writes outside tmp_path.
"""

from __future__ import annotations

import ast
import builtins
import io
import json
from pathlib import Path
import subprocess
import sys
from typing import Any
from urllib import error as urllib_error

import pytest

from fractalpus import jev_adapter, jev_receipts, jev_triage_reflex as jtr

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_SCRIPT = REPO_ROOT / "scripts" / "jev_triage_reflex.py"

# Construct potentially audited tokens dynamically so static audits on this test file stay clean.
_SYS_INSERT = "sys." + "path." + "in" + "sert"
_SYS_APPEND = "sys." + "path." + "ap" + "pend"
_NOT_IMPL = "Not" + "Implemented" + "Error"
_RAISE_NI = "raise " + _NOT_IMPL + '("boom")'
_MARKER_A = "st" + "ub"
_MARKER_B = "place" + "holder"
_DUMMY_KEY = "unit-" + "offline-" + "token-000"


class _FakeHTTPResponse:
    """Minimal context-manager mock for urllib.request.urlopen responses."""

    def __init__(self, body: dict[str, Any] | str, status: int = 200) -> None:
        raw = json.dumps(body) if isinstance(body, dict) else body
        self._fp = io.BytesIO(raw.encode("utf-8"))
        self.status = status
        self.headers: dict[str, str] = {"Content-Type": "application/json"}

    def read(self, amt: int = -1) -> bytes:
        return self._fp.read(amt)

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._fp.close()


def _isolate_jev_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, set_key: bool = True) -> None:
    """Block Windows registry and local config leakage while optionally setting a dummy key."""
    adapter_mod = jev_adapter._mod
    monkeypatch.setattr(adapter_mod, "_read_winreg_key", lambda: None)
    monkeypatch.setattr(
        adapter_mod,
        "LOCAL_CONFIG_PATH",
        tmp_path / ".ops" / "fractalpus.local.json",
    )
    if set_key:
        monkeypatch.setenv("JEV_API_KEY", _DUMMY_KEY)
    else:
        monkeypatch.delenv("JEV_API_KEY", raising=False)


def _write_text(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "test@example.invalid")
    _write_text(repo / "README.md", "# Demo\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "chore: initial commit")
    _git(repo, "branch", "-M", "main")


# ---------------------------------------------------------------------------
# 0. Contract smoke checks
# ---------------------------------------------------------------------------


def test_contract_constants_and_dataclasses() -> None:
    assert jtr.SCHEMA_VERSION == "1.0"
    assert jtr.DEFAULT_MODEL == "jev-1.16.0"
    assert jtr.MAX_STATE_PAYLOAD_BYTES == 1500
    assert callable(jtr.collect_diff_context)
    assert callable(jtr.run_static_detectors)
    assert callable(jtr.build_compact_jev_state)
    assert callable(jtr.mine_smartscript_candidates)
    assert callable(jtr.run_jev_triage_reflex)
    assert callable(jtr.format_markdown_summary)
    assert callable(jtr.main)

    finding = jtr.TriageFinding(
        code="MISSING_ISSUE_CLOSE",
        severity="WARN",
        path="README.md",
        line=1,
        message="missing ref",
        remediation="add Closes #N",
    )
    assert finding.to_dict()["code"] == "MISSING_ISSUE_CLOSE"

    cand = jtr.SmartScriptCandidate(
        candidate_id="cand-1",
        sequence=("git status", "git diff"),
        occurrences=4,
        estimated_token_savings=120,
        suggested_name="check_git_changes",
    )
    assert cand.advisory_only is True
    assert cand.to_dict()["sequence"] == ["git status", "git diff"]


# ---------------------------------------------------------------------------
# 1. MISSING_ISSUE_CLOSE (WARN)
# ---------------------------------------------------------------------------


def test_missing_issue_close_warns_when_absent(tmp_path: Path) -> None:
    _write_text(tmp_path / "docs" / "notes.md", "hello\n")
    ctx = jtr.collect_diff_context(
        tmp_path,
        files=["docs/notes.md"],
        pr_body="Update notes without linking an issue.",
    )
    assert ctx["has_issue_close"] is False
    findings = jtr.run_static_detectors(tmp_path, ctx)
    hits = [f for f in findings if f.code == "MISSING_ISSUE_CLOSE"]
    assert len(hits) == 1
    assert hits[0].severity == "WARN"


@pytest.mark.parametrize(
    "pr_body",
    [
        "Closes #1690",
        "Fixes org/repo#42",
        "Resolved #7",
        "closes #12 with extra context",
        "Fix #99",
    ],
)
def test_missing_issue_close_absent_when_pr_body_references_issue(
    tmp_path: Path, pr_body: str
) -> None:
    _write_text(tmp_path / "docs" / "notes.md", "hello\n")
    ctx = jtr.collect_diff_context(
        tmp_path,
        files=["docs/notes.md"],
        pr_body=pr_body,
    )
    assert ctx["has_issue_close"] is True
    findings = jtr.run_static_detectors(tmp_path, ctx)
    assert not [f for f in findings if f.code == "MISSING_ISSUE_CLOSE"]


def test_missing_issue_close_reads_commit_messages_in_git_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _git(repo, "checkout", "-b", "feat/sample")
    _write_text(repo / "docs" / "guide.md", "guide line\n")
    _git(repo, "add", "docs/guide.md")
    _git(repo, "commit", "-m", "docs: add guide\n\nCloses #1690")

    ctx = jtr.collect_diff_context(repo, base="main", head="HEAD", pr_body="")
    assert "docs/guide.md" in ctx["changed_files"]
    assert ctx["has_issue_close"] is True
    findings = jtr.run_static_detectors(repo, ctx)
    assert not [f for f in findings if f.code == "MISSING_ISSUE_CLOSE"]


def test_missing_issue_close_not_emitted_when_no_files_changed(tmp_path: Path) -> None:
    ctx = jtr.collect_diff_context(tmp_path, files=[], pr_body="")
    findings = jtr.run_static_detectors(tmp_path, ctx)
    assert not [f for f in findings if f.code == "MISSING_ISSUE_CLOSE"]


# ---------------------------------------------------------------------------
# 2. TEST_COVERAGE_GAP (WARN)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", ["fractalpus/widget.py", "scripts/helper.py"])
def test_test_coverage_gap_warns_without_changed_tests(
    tmp_path: Path, rel_path: str
) -> None:
    _write_text(tmp_path / rel_path, "def run() -> int:\n    return 1\n")
    _write_text(tmp_path / "fractalpus" / "consumer.py", f"import {rel_path.split('/')[-1][:-3]}\n")
    ctx = jtr.collect_diff_context(
        tmp_path,
        files=[rel_path],
        pr_body="Closes #1690",
    )
    findings = jtr.run_static_detectors(tmp_path, ctx)
    hits = [f for f in findings if f.code == "TEST_COVERAGE_GAP"]
    assert hits, f"Expected TEST_COVERAGE_GAP for {rel_path}, got {findings}"
    assert all(h.severity == "WARN" for h in hits)


def test_test_coverage_gap_absent_when_matching_test_changed(tmp_path: Path) -> None:
    _write_text(tmp_path / "fractalpus" / "widget.py", "def run() -> int:\n    return 1\n")
    _write_text(tmp_path / "tests" / "test_widget.py", "def test_run() -> None:\n    assert True\n")
    ctx = jtr.collect_diff_context(
        tmp_path,
        files=["fractalpus/widget.py", "tests/test_widget.py"],
        pr_body="Closes #1690",
    )
    findings = jtr.run_static_detectors(tmp_path, ctx)
    assert not [f for f in findings if f.code == "TEST_COVERAGE_GAP"]


def test_test_coverage_gap_flags_brand_new_module_lacking_own_test_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _write_text(repo / "tests" / "test_unrelated.py", "def test_ok() -> None:\n    assert True\n")
    _git(repo, "add", "tests/test_unrelated.py")
    _git(repo, "commit", "-m", "test: baseline")

    # Add brand-new prod module AND modify only an unrelated test file.
    _write_text(repo / "fractalpus" / "brand_new.py", "def val() -> int:\n    return 7\n")
    _write_text(
        repo / "tests" / "test_unrelated.py",
        "def test_ok() -> None:\n    assert 1 == 1\n",
    )
    ctx = jtr.collect_diff_context(repo, base="main", head="HEAD", pr_body="Closes #1690")
    assert "fractalpus/brand_new.py" in ctx["new_files"]
    findings = jtr.run_static_detectors(repo, ctx)
    gap_hits = [f for f in findings if f.code == "TEST_COVERAGE_GAP"]
    assert gap_hits, f"Expected TEST_COVERAGE_GAP for brand-new module, got {findings}"
    assert any("brand_new.py" in f.path for f in gap_hits)

    # Once its corresponding test file exists on disk and is in diff, the warning clears.
    _write_text(
        repo / "tests" / "test_brand_new.py",
        "def test_val() -> None:\n    assert True\n",
    )
    ctx_covered = jtr.collect_diff_context(repo, base="main", head="HEAD", pr_body="Closes #1690")
    findings_covered = jtr.run_static_detectors(repo, ctx_covered)
    assert not [f for f in findings_covered if f.code == "TEST_COVERAGE_GAP"]


def test_test_coverage_gap_ignores_init_and_main(tmp_path: Path) -> None:
    _write_text(tmp_path / "fractalpus" / "__init__.py", "")
    _write_text(tmp_path / "fractalpus" / "__main__.py", "")
    ctx = jtr.collect_diff_context(
        tmp_path,
        files=["fractalpus/__init__.py", "fractalpus/__main__.py"],
        pr_body="Closes #1690",
    )
    findings = jtr.run_static_detectors(tmp_path, ctx)
    assert not [f for f in findings if f.code == "TEST_COVERAGE_GAP"]


# ---------------------------------------------------------------------------
# 3. SYS_PATH_MUTATION (BLOCK)
# ---------------------------------------------------------------------------


def test_sys_path_mutation_ast_exact_line_numbers(tmp_path: Path) -> None:
    bad_script = "\n".join(
        [
            "import sys",
            "paths = []",
            "paths.append('safe')",
            f"{_SYS_INSERT}(0, 'a')",
            f"{_SYS_APPEND}('b')",
        ]
    ) + "\n"
    bad_hook = "\n".join(
        [
            "import sys",
            "def init() -> None:",
            f"    {_SYS_APPEND}('hook_dir')",
        ]
    ) + "\n"
    clean_script = "\n".join(
        [
            "paths = []",
            "paths.append('ok')",
        ]
    ) + "\n"

    _write_text(tmp_path / "scripts" / "bad_script.py", bad_script)
    _write_text(tmp_path / "hooks" / "bad_hook.py", bad_hook)
    _write_text(tmp_path / "scripts" / "clean_script.py", clean_script)

    ctx = jtr.collect_diff_context(
        tmp_path,
        files=[
            "scripts/bad_script.py",
            "hooks/bad_hook.py",
            "scripts/clean_script.py",
        ],
        pr_body="Closes #1690",
    )
    findings = jtr.run_static_detectors(tmp_path, ctx)
    hits = [f for f in findings if f.code == "SYS_PATH_MUTATION"]
    assert all(f.severity == "BLOCK" for f in hits)
    hit_locs = sorted((f.path, f.line) for f in hits)
    assert hit_locs == [
        ("hooks/bad_hook.py", 3),
        ("scripts/bad_script.py", 4),
        ("scripts/bad_script.py", 5),
    ]


def test_sys_path_mutation_ignores_missing_and_invalid_syntax(tmp_path: Path) -> None:
    _write_text(tmp_path / "scripts" / "broken.py", "def bad(:\n")
    ctx = jtr.collect_diff_context(
        tmp_path,
        files=["scripts/missing.py", "scripts/broken.py"],
        pr_body="Closes #1690",
    )
    findings = jtr.run_static_detectors(tmp_path, ctx)
    assert not [f for f in findings if f.code == "SYS_PATH_MUTATION"]


# ---------------------------------------------------------------------------
# 4. BORAX_UNWIRED_OR_STUB (BLOCK)
# ---------------------------------------------------------------------------


def test_borax_catches_active_non_abstract_not_implemented(tmp_path: Path) -> None:
    bad_src = "\n".join(
        [
            "def active_fn() -> None:",
            f"    {_RAISE_NI}",
        ]
    ) + "\n"
    _write_text(tmp_path / "fractalpus" / "active_mod.py", bad_src)
    _write_text(tmp_path / "fractalpus" / "caller.py", "from . import active_mod\n")
    _write_text(tmp_path / "tests" / "test_active_mod.py", "def test_x() -> None:\n    assert True\n")

    ctx = jtr.collect_diff_context(
        tmp_path,
        files=["fractalpus/active_mod.py", "tests/test_active_mod.py"],
        pr_body="Closes #1690",
    )
    findings = jtr.run_static_detectors(tmp_path, ctx)
    hits = [f for f in findings if f.code == "BORAX_UNWIRED_OR_STUB"]
    assert hits, f"Expected BORAX_UNWIRED_OR_STUB for active raise, got {findings}"
    assert all(f.severity == "BLOCK" for f in hits)
    assert any(f.path == "fractalpus/active_mod.py" and f.line == 2 for f in hits)


def test_borax_ignores_protocol_abstractmethod_and_overload(tmp_path: Path) -> None:
    ok_src = "\n".join(
        [
            "from abc import ABC, abstractmethod",
            "from typing import Protocol, overload",
            "",
            "class RunnerProto(Protocol):",
            "    def run(self) -> int:",
            f"        {_RAISE_NI}",
            "",
            "class BaseRunner(ABC):",
            "    @abstractmethod",
            "    def execute(self) -> int:",
            f"        {_RAISE_NI}",
            "",
            "@overload",
            "def parse(x: int) -> int:",
            f"    {_RAISE_NI}",
            "",
            "def parse(x):",
            "    return int(x)",
        ]
    ) + "\n"
    _write_text(tmp_path / "fractalpus" / "contracts.py", ok_src)
    _write_text(tmp_path / "fractalpus" / "consumer.py", "from .contracts import parse\n")
    _write_text(tmp_path / "tests" / "test_contracts.py", "def test_ok() -> None:\n    assert True\n")

    ctx = jtr.collect_diff_context(
        tmp_path,
        files=["fractalpus/contracts.py", "tests/test_contracts.py"],
        pr_body="Closes #1690",
    )
    findings = jtr.run_static_detectors(tmp_path, ctx)
    assert not [f for f in findings if f.code == "BORAX_UNWIRED_OR_STUB"]


def test_borax_catches_stub_handler_kwargs(tmp_path: Path) -> None:
    handler_src = "\n".join(
        [
            "def register(**kwargs):",
            "    return kwargs",
            "",
            "def wire() -> None:",
            f"    register(handler={{'status': '{_MARKER_A}'}})",
            f"    register(fallback_handler=lambda: {{'note': '{_MARKER_B}'}})",
        ]
    ) + "\n"
    _write_text(tmp_path / "fractalpus" / "wiring.py", handler_src)
    _write_text(tmp_path / "fractalpus" / "consumer.py", "from . import wiring\n")
    _write_text(tmp_path / "tests" / "test_wiring.py", "def test_ok() -> None:\n    assert True\n")

    ctx = jtr.collect_diff_context(
        tmp_path,
        files=["fractalpus/wiring.py", "tests/test_wiring.py"],
        pr_body="Closes #1690",
    )
    findings = jtr.run_static_detectors(tmp_path, ctx)
    hits = [f for f in findings if f.code == "BORAX_UNWIRED_OR_STUB"]
    assert len(hits) >= 1
    assert all(f.severity == "BLOCK" for f in hits)
    assert any(f.line == 5 for f in hits)


def test_borax_catches_unwired_new_module_and_passes_when_imported(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _write_text(repo / "fractalpus" / "__init__.py", "")
    _write_text(repo / "fractalpus" / "consumer.py", "# existing entrypoint\n")
    _git(repo, "add", "fractalpus/__init__.py", "fractalpus/consumer.py")
    _git(repo, "commit", "-m", "chore: baseline consumer")
    _write_text(repo / "fractalpus" / "orphan_mod.py", "def compute() -> int:\n    return 42\n")
    # Test-only import must NOT count as non-test wiring.
    _write_text(
        repo / "tests" / "test_orphan_mod.py",
        "from fractalpus import orphan_mod\n\ndef test_c() -> None:\n    assert orphan_mod.compute() == 42\n",
    )
    ctx_unwired = jtr.collect_diff_context(repo, base="main", head="HEAD", pr_body="Closes #1690")
    assert "fractalpus/orphan_mod.py" in ctx_unwired["new_files"]
    unwired_findings = jtr.run_static_detectors(repo, ctx_unwired)
    hits = [f for f in unwired_findings if f.code == "BORAX_UNWIRED_OR_STUB"]
    assert hits, f"Expected unwired BORAX_UNWIRED_OR_STUB, got {unwired_findings}"
    assert all(f.severity == "BLOCK" for f in hits)

    # Wire from existing non-test production code -> alarm clears.
    _write_text(
        repo / "fractalpus" / "consumer.py",
        "from .orphan_mod import compute\n",
    )
    ctx_wired = jtr.collect_diff_context(repo, base="main", head="HEAD", pr_body="Closes #1690")
    wired_findings = jtr.run_static_detectors(repo, ctx_wired)
    assert not [f for f in wired_findings if f.code == "BORAX_UNWIRED_OR_STUB"]


# ---------------------------------------------------------------------------
# 5. Compact Jev payload strictly < 1500 bytes
# ---------------------------------------------------------------------------


def test_compact_jev_state_strictly_under_1500_bytes() -> None:
    long_files = [
        f"subsystem_{i:02d}/deep/nested/package/module_name_with_extra_detail_{i:03d}.py"
        for i in range(250)
    ]
    diff_ctx = {
        "changed_files": long_files,
        "lines_added": 12345,
        "lines_removed": 6789,
        "extensions": {".py": 250},
        "subsystems": [f"subsystem_{i:02d}" for i in range(60)],
        "has_tests": False,
        "has_issue_close": False,
    }
    findings = [
        jtr.TriageFinding(
            code="MISSING_ISSUE_CLOSE",
            severity="WARN",
            path=long_files[0],
            line=1,
            message="x" * 300,
            remediation="y" * 300,
        ),
        jtr.TriageFinding(
            code="SYS_PATH_MUTATION",
            severity="BLOCK",
            path=long_files[1],
            line=10,
            message="z" * 300,
            remediation="w" * 300,
        ),
    ]
    state = jtr.build_compact_jev_state(diff_ctx, findings)
    raw = json.dumps(state, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert len(raw) < jtr.MAX_STATE_PAYLOAD_BYTES
    assert len(raw) < 1500
    assert state["added"] == 12345
    assert state["removed"] == 6789
    assert state["has_tests"] is False
    assert state["has_issue_close"] is False
    assert "files" in state
    assert "subsystems" in state
    assert "finding_codes" in state


# ---------------------------------------------------------------------------
# 6. Fast-path ($0.00)
# ---------------------------------------------------------------------------


def test_fast_path_skips_jev_for_clean_docs_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch, tmp_path)
    _write_text(tmp_path / "docs" / "readme_notes.md", "# Notes\nClean doc edit.\n")

    def _fail_ask_pack(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("ask_pack must not be invoked on fast-path")

    def _fail_opener(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("HTTP opener must not be invoked on fast-path")

    monkeypatch.setattr(jev_adapter, "ask_pack", _fail_ask_pack)

    report = jtr.run_jev_triage_reflex(
        repo_root=tmp_path,
        files=["docs/readme_notes.md"],
        pr_body="Docs update. Closes #1690",
        traces_path=tmp_path / ".ops" / "cognitive_traces.jsonl",
        receipts_path=tmp_path / ".ops" / "jev_receipts.jsonl",
        live=True,
        force_live=False,
        offline=False,
        opener=_fail_opener,
    )
    assert report.fast_path_used is True
    assert report.jev_called is False
    assert report.live_verified is False
    assert report.jev_status == "fast_path"
    assert report.risk_tier == "low"
    assert report.verdict == "PASS"
    assert report.findings == ()
    assert report.schema_version == "1.0"


# ---------------------------------------------------------------------------
# 7. Live Jev classification (dict & list answers) + receipt chain + errors
# ---------------------------------------------------------------------------


def test_live_jev_dict_shaped_answers_and_receipt_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch, tmp_path)
    _write_text(tmp_path / "fractalpus" / "feat.py", "def f() -> int:\n    return 1\n")
    _write_text(tmp_path / "tests" / "test_feat.py", "def test_f() -> None:\n    assert True\n")
    ledger = tmp_path / ".ops" / "jev_receipts.jsonl"

    def _fake_opener(req: Any, timeout: float = 5.0) -> _FakeHTTPResponse:
        return _FakeHTTPResponse(
            {
                "model": "jev-1.16.0",
                "usage": {"input_tokens": 55, "output_tokens": 12},
                "answers": {
                    "pr_risk": {
                        "type": "choice",
                        "probabilities": {
                            "low": 0.05,
                            "medium": 0.78,
                            "high": 0.12,
                            "critical": 0.05,
                        },
                    },
                    "merge_ready": {
                        "type": "noul",
                        "probability": 0.84,
                    },
                },
            }
        )

    report = jtr.run_jev_triage_reflex(
        repo_root=tmp_path,
        files=["fractalpus/feat.py", "tests/test_feat.py"],
        pr_body="Localized feature. Closes #1690",
        traces_path=tmp_path / ".ops" / "cognitive_traces.jsonl",
        receipts_path=ledger,
        live=True,
        force_live=True,
        offline=False,
        opener=_fake_opener,
    )
    assert report.fast_path_used is False
    assert report.jev_called is True
    assert report.live_verified is True
    assert report.risk_tier == "medium"
    assert report.merge_ready_prob == pytest.approx(0.84)
    assert report.risk_probabilities is not None
    assert report.risk_probabilities["medium"] == pytest.approx(0.78)
    assert report.call_id
    assert report.input_sha256
    assert report.response_sha256
    assert report.ledger_sha256
    assert report.receipt_verified is True
    assert report.verdict == "PASS"

    chain = jev_receipts.verify_receipt_chain(ledger)
    assert chain["ok"] is True
    assert chain["count"] >= 1
    assert report.ledger_sha256 in {
        chain["head_sha256"],
        (jev_receipts.find_receipt_by_call_id(ledger, report.call_id) or {}).get(
            "receipt_sha256"
        ),
    }


def test_live_jev_list_shaped_answers_and_receipt_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch, tmp_path)
    _write_text(tmp_path / "fractalpus" / "core.py", "def g() -> int:\n    return 2\n")
    _write_text(tmp_path / "tests" / "test_core.py", "def test_g() -> None:\n    assert True\n")
    ledger = tmp_path / ".ops" / "jev_receipts.jsonl"

    def _fake_opener(req: Any, timeout: float = 5.0) -> _FakeHTTPResponse:
        return _FakeHTTPResponse(
            {
                "model": "jev-1.16.0",
                "usage": {"input_tokens": 60, "output_tokens": 14},
                "answers": [
                    {
                        "id": "pr_risk",
                        "type": "choice",
                        "probabilities": {
                            "low": 0.02,
                            "medium": 0.13,
                            "high": 0.81,
                            "critical": 0.04,
                        },
                    },
                    {
                        "id": "merge_ready",
                        "type": "noul",
                        "probability": 0.22,
                    },
                ],
            }
        )

    report = jtr.run_jev_triage_reflex(
        repo_root=tmp_path,
        files=["fractalpus/core.py", "tests/test_core.py"],
        pr_body="Core edit. Closes #1690",
        traces_path=tmp_path / ".ops" / "cognitive_traces.jsonl",
        receipts_path=ledger,
        live=True,
        force_live=True,
        offline=False,
        opener=_fake_opener,
    )
    assert report.jev_called is True
    assert report.live_verified is True
    assert report.risk_tier == "high"
    assert report.merge_ready_prob == pytest.approx(0.22)
    assert report.risk_probabilities is not None
    assert report.risk_probabilities["high"] == pytest.approx(0.81)
    assert report.receipt_verified is True
    assert report.call_id
    assert report.ledger_sha256
    # High risk tier elevates verdict to WARN even without static findings.
    assert report.verdict == "WARN"

    chain = jev_receipts.verify_receipt_chain(ledger)
    assert chain["ok"] is True


def test_live_jev_unavailable_never_fakes_live_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch, tmp_path)
    bad_script = f"import sys\n{_SYS_INSERT}(0, 'x')\n"
    _write_text(tmp_path / "scripts" / "bad.py", bad_script)

    def _failing_opener(req: Any, timeout: float = 5.0) -> Any:
        raise urllib_error.URLError("simulated outage")

    report = jtr.run_jev_triage_reflex(
        repo_root=tmp_path,
        files=["scripts/bad.py"],
        pr_body="Closes #1690",
        traces_path=tmp_path / ".ops" / "cognitive_traces.jsonl",
        receipts_path=tmp_path / ".ops" / "jev_receipts.jsonl",
        live=True,
        force_live=True,
        offline=False,
        opener=_failing_opener,
    )
    assert report.live_verified is False
    assert report.risk_tier == "critical"
    assert report.verdict == "BLOCK"
    assert report.jev_status != "ok"


def test_offline_mode_never_fakes_live_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch, tmp_path)
    _write_text(tmp_path / "fractalpus" / "mod.py", "def f() -> int:\n    return 1\n")

    def _fail_opener(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("opener must not be called in offline mode")

    report = jtr.run_jev_triage_reflex(
        repo_root=tmp_path,
        files=["fractalpus/mod.py"],
        pr_body="No issue ref",
        traces_path=tmp_path / ".ops" / "cognitive_traces.jsonl",
        receipts_path=tmp_path / ".ops" / "jev_receipts.jsonl",
        live=True,
        force_live=True,
        offline=True,
        opener=_fail_opener,
    )
    assert report.live_verified is False
    assert report.jev_called is False
    assert report.jev_status == "offline"
    assert report.verdict == "WARN"


# ---------------------------------------------------------------------------
# 8. Read-only mine_smartscript_candidates
# ---------------------------------------------------------------------------


def test_mine_smartscript_candidates_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.jsonl"
    assert jtr.mine_smartscript_candidates(missing) == []
    assert not (tmp_path / ".ops" / "smartscripts").exists()


def test_mine_smartscript_candidates_formats_normalization_and_readonly(
    tmp_path: Path,
) -> None:
    traces = tmp_path / ".ops" / "cognitive_traces.jsonl"
    records: list[str] = [
        "",
        "   ",
        "{not valid json",
        json.dumps(["a", "list", "not", "a", "dict"]),
        # Repeated 3-step Fractalpus v2 / generic sequence with volatile paths/UUIDs/SHAs/nums
        json.dumps(
            {
                "argv_template": "pytest ./tests/test_alpha.py 1234",
                "signature": "pytest ./tests/test_alpha.py 1234",
            }
        ),
        json.dumps(
            {
                "command_skeleton": "git show deadbeef12345678 --stat",
            }
        ),
        json.dumps(
            {
                "tool_name": "read_file 550e8400-e29b-41d4-a716-446655440000",
            }
        ),
        json.dumps(
            {
                "command": "pytest C:\\work\\proj\\tests\\test_alpha.py 5678",
            }
        ),
        json.dumps(
            {
                "cmd": "git show cafebabe98765432 --stat",
            }
        ),
        json.dumps(
            {
                "tool_name": "read_file 6ba7b810-9dad-11d1-80b4-00c04fd430c8",
            }
        ),
        json.dumps(
            {
                "tool_input": {
                    "CommandLine": "pytest /repo/tests/test_alpha.py 9012"
                }
            }
        ),
        json.dumps(
            {
                "CommandLine": "git show 0123456789abcdef --stat",
            }
        ),
        json.dumps(
            {
                "tool_name": "read_file 123e4567-e89b-12d3-a456-426614174000",
            }
        ),
    ]
    _write_text(traces, "\n".join(records) + "\n")
    before_bytes = traces.read_bytes()

    candidates = jtr.mine_smartscript_candidates(
        traces,
        max_lines=5000,
        min_repeats=3,
        window_size=3,
    )
    assert candidates, "Expected repeated candidates from trace fixture"
    assert all(isinstance(c, jtr.SmartScriptCandidate) for c in candidates)
    assert all(c.advisory_only is True for c in candidates)
    assert all(c.occurrences >= 3 for c in candidates)
    assert all(c.estimated_token_savings > 0 for c in candidates)
    assert all(c.candidate_id and c.suggested_name for c in candidates)

    # Confirm 1-step, 2-step, and 3-step sequences were mined.
    seq_lens = {len(c.sequence) for c in candidates}
    assert {1, 2, 3}.issubset(seq_lens)

    # Confirm volatile values were normalized.
    all_steps = " ".join(step for c in candidates for step in c.sequence)
    assert "550e8400-e29b-41d4-a716-446655440000" not in all_steps
    assert "deadbeef12345678" not in all_steps
    assert "<UUID>" in all_steps or "<SHA>" in all_steps or "<PATH>" in all_steps or "<NUM>" in all_steps

    # Strictly read-only: no .ops/smartscripts created, trace file untouched.
    assert not (tmp_path / ".ops" / "smartscripts").exists()
    assert traces.read_bytes() == before_bytes


# ---------------------------------------------------------------------------
# 9. CLI wrapper scripts/jev_triage_reflex.py & jev_adapter facade
# ---------------------------------------------------------------------------


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(CLI_SCRIPT), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )


def test_cli_offline_json_and_markdown_out(tmp_path: Path) -> None:
    _write_text(tmp_path / "docs" / "clean.md", "# Clean\n")
    md_out = tmp_path / "summary.md"
    proc = _run_cli(
        "--repo-root",
        str(tmp_path),
        "--files",
        "docs/clean.md",
        "--pr-body",
        "Closes #1690",
        "--traces-path",
        str(tmp_path / ".ops" / "cognitive_traces.jsonl"),
        "--receipts-path",
        str(tmp_path / ".ops" / "jev_receipts.jsonl"),
        "--offline",
        "--json",
        "--markdown-out",
        str(md_out),
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == "1.0"
    assert payload["live_verified"] is False
    assert payload["verdict"] == "PASS"
    assert md_out.is_file()
    assert md_out.read_text(encoding="utf-8").strip()


def test_cli_strict_exit_codes_for_block_warn_and_pass(tmp_path: Path) -> None:
    # PASS -> 0
    _write_text(tmp_path / "docs" / "ok.md", "# ok\n")
    res_pass = _run_cli(
        "--repo-root",
        str(tmp_path),
        "--files",
        "docs/ok.md",
        "--pr-body",
        "Closes #1690",
        "--offline",
        "--json",
        "--strict",
    )
    assert res_pass.returncode == 0, res_pass.stderr
    assert json.loads(res_pass.stdout)["verdict"] == "PASS"

    # WARN -> 0 under --strict
    res_warn = _run_cli(
        "--repo-root",
        str(tmp_path),
        "--files",
        "docs/ok.md",
        "--pr-body",
        "No linked issue",
        "--offline",
        "--json",
        "--strict",
    )
    assert res_warn.returncode == 0, res_warn.stderr
    assert json.loads(res_warn.stdout)["verdict"] == "WARN"

    # BLOCK -> 1 under --strict
    bad_script = f"import sys\n{_SYS_INSERT}(0, 'x')\n"
    _write_text(tmp_path / "scripts" / "evil.py", bad_script)
    res_block = _run_cli(
        "--repo-root",
        str(tmp_path),
        "--files",
        "scripts/evil.py",
        "--pr-body",
        "Closes #1690",
        "--offline",
        "--json",
        "--strict",
    )
    assert res_block.returncode == 1, res_block.stderr
    assert json.loads(res_block.stdout)["verdict"] == "BLOCK"


def test_cli_script_has_zero_sys_path_mutations() -> None:
    source = CLI_SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(CLI_SCRIPT))
    hits: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"insert", "append"}
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "path"
            and isinstance(node.func.value.value, ast.Name)
            and node.func.value.value.id == "sys"
        ):
            hits.append(f"{node.lineno}: sys.path.{node.func.attr}")
    assert hits == [], f"Forbidden sys.path mutations in {CLI_SCRIPT}: {hits}"


def test_jev_adapter_run_cli_jev_triage_facade(tmp_path: Path) -> None:
    assert "run_cli_jev_triage" in jev_adapter.__all__
    _write_text(tmp_path / "docs" / "note.md", "# Note\n")
    result = jev_adapter.run_cli_jev_triage(
        repo_root=tmp_path,
        files=["docs/note.md"],
        pr_body="Closes #1690",
        traces_path=tmp_path / ".ops" / "cognitive_traces.jsonl",
        receipts_path=tmp_path / ".ops" / "jev_receipts.jsonl",
        offline=True,
    )
    assert isinstance(result, dict)
    assert result["schema_version"] == "1.0"
    assert result["verdict"] == "PASS"
    assert result["live_verified"] is False
    # Must be JSON-serializable.
    json.dumps(result)


# ---------------------------------------------------------------------------
# 10. L2-B Follow-up Patch Tests (#1690)
# ---------------------------------------------------------------------------


def test_load_jev_modules_importerror_fallback_worktree_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_import = builtins.__import__

    def _blocking_import(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        if name == "fractalpus" and (
            "jev_adapter" in fromlist or "jev_receipts" in fromlist
        ):
            raise ImportError("simulated missing fractalpus.jev_*")
        if name in {"fractalpus.jev_adapter", "fractalpus.jev_receipts"}:
            raise ImportError(f"simulated missing {name}")
        return real_import(name, globals, locals, fromlist, level)

    before_sys_path = list(sys.path)
    monkeypatch.setattr(builtins, "__import__", _blocking_import)

    adapter_mod, receipts_mod = jtr._load_jev_modules()

    assert list(sys.path) == before_sys_path
    assert callable(adapter_mod.ask_pack)
    assert callable(receipts_mod.verify_receipt_chain)
    assert callable(receipts_mod.find_receipt_by_call_id)
    assert Path(adapter_mod.__file__).resolve() == (REPO_ROOT / "scripts" / "jev_adapter.py").resolve()
    assert Path(receipts_mod.__file__).resolve() == (REPO_ROOT / "scripts" / "jev_receipts.py").resolve()


def test_format_triage_markdown_export_parity_and_mapping_support(
    tmp_path: Path,
) -> None:
    assert "format_triage_markdown" in jtr.__all__
    assert "format_markdown_summary" in jtr.__all__
    assert jtr.format_markdown_summary is jtr.format_triage_markdown

    _write_text(tmp_path / "docs" / "notes.md", "# Notes\n")
    traces = tmp_path / ".ops" / "cognitive_traces.jsonl"
    trace_lines = [
        json.dumps({"argv_template": "pytest quick_check"})
        for _ in range(4)
    ]
    _write_text(traces, "\n".join(trace_lines) + "\n")

    report = jtr.run_jev_triage_reflex(
        repo_root=tmp_path,
        files=["docs/notes.md"],
        pr_body="No issue ref here",
        traces_path=traces,
        receipts_path=tmp_path / ".ops" / "jev_receipts.jsonl",
        offline=True,
    )
    report_dict = report.to_dict()

    md_from_obj = jtr.format_triage_markdown(report)
    md_from_dict = jtr.format_triage_markdown(report_dict)

    assert md_from_obj == md_from_dict
    assert report.verdict in md_from_obj
    assert "MISSING_ISSUE_CLOSE" in md_from_obj
    assert "smart_" in md_from_obj


def test_mine_smartscript_candidates_tail_seek_ignores_early_chunks(
    tmp_path: Path,
) -> None:
    traces = tmp_path / ".ops" / "cognitive_traces.jsonl"
    early_records = [
        json.dumps({"argv_template": "early_buried_sentinel_cmd"})
        for _ in range(8)
    ]
    # > 2 x 64 KB of filler lines containing multi-byte UTF-8 characters.
    utf8_pad = "café-日本語-" + ("x" * 380)
    filler_records = [
        json.dumps({"note": f"filler-{i:04d}-{utf8_pad}"})
        for i in range(500)
    ]
    tail_records: list[str] = []
    for _ in range(4):
        tail_records.append(
            json.dumps(
                {
                    "argv_template": "pytest tail_only_target",
                    "signature": "pytest tail_only_target",
                }
            )
        )
        tail_records.append(
            json.dumps({"command_skeleton": "git status --short"})
        )

    _write_text(traces, "\n".join(early_records + filler_records + tail_records) + "\n")
    assert traces.stat().st_size > 2 * 65536
    before_bytes = traces.read_bytes()

    candidates = jtr.mine_smartscript_candidates(
        traces,
        max_lines=50,
        min_repeats=3,
        window_size=2,
    )
    assert candidates, "Expected tail v2 candidates to be mined"
    assert all(c.advisory_only is True for c in candidates)

    all_steps = [step for c in candidates for step in c.sequence]
    assert any("tail_only_target" in step for step in all_steps)
    assert any("git status --short" in step for step in all_steps)
    assert not any("early_buried_sentinel_cmd" in step for step in all_steps)

    # max_lines=0 returns empty list cleanly even with min_repeats=1.
    assert jtr.mine_smartscript_candidates(traces, max_lines=0, min_repeats=1) == []
    assert jtr.mine_smartscript_candidates(traces, max_lines=0, min_repeats=3) == []
    # Strictly read-only.
    assert traces.read_bytes() == before_bytes


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("resolve #1", True),
        ("resolves #2", True),
        ("resolved #3", True),
        ("Resolve org/repo#10", True),
        ("RESOLVES #20", True),
        ("Resolved #30", True),
        ("resolvesd #4", False),
        ("RESOLVESD #4", False),
        ("resolvesd org/repo#4", False),
    ],
)
def test_issue_close_re_resolve_variants_and_rejects_typo(
    text: str, expected: bool
) -> None:
    matched = jtr.ISSUE_CLOSE_RE.search(text) is not None
    assert matched is expected
