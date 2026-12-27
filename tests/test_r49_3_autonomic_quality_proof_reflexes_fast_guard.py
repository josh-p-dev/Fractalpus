"""Behavioral tests for R49-3 Wave 1 autonomic quality & proof reflexes (fast guard)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import pytest

from fractalpus.octopus_reflexes.fast_reflex import FastReflexResult, run_fast_edit_reflex
from fractalpus.octopus_reflexes.ledger import emit_organ_receipt, summarize_organ_ledger
from hooks import fractal_topology_guard as ftg
from hooks.guards import octopus_quality_reflex_guard
from hooks.guards._self_test_part2 import run_part2


def _fake_github_token() -> str:
    return "ghp_" + "A1b2C3d4E5f6G7h8I9j0" + "K1l2M3n4O5p6Q7r8"


def _fake_openai_key() -> str:
    return "sk-" + "proj-" + "1234567890abcdef" * 2


def _fake_aws_key() -> str:
    return "AKIA" + "0123456789ABCDEF"


def _fake_private_key_header() -> str:
    return "-----" + "BEGIN " + "RSA " + "PRIVATE " + "KEY" + "-----"


def _bloated_python_source() -> str:
    """Generate a real complex Python module with deep nesting and excess parameters."""
    lines = [
        "def overly_complex_handler(a, b, c, d, e, f, g, h, i, j):",
        "    total = 0",
        "    if a:",
        "        for x in range(3):",
        "            if b:",
        "                while c:",
        "                    if d:",
        "                        try:",
        "                            if e:",
        "                                total += x",
        "                        except Exception:",
        "                            total -= 1",
        "                    break",
        "    return total",
        "",
    ]
    # Add realistic padding functions to cross typical god-file thresholds too.
    for idx in range(90):
        lines.extend(
            [
                f"def helper_{idx}(x, y):",
                "    if x > y:",
                "        return x - y",
                "    return y - x",
                "",
            ]
        )
    return "\n".join(lines)


def test_clean_edit_passes_and_writes_capability_ledger(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    ledger = repo / ".ops" / "capability_ledger.jsonl"
    clean_code = "def add(x: int, y: int) -> int:\n    return x + y\n"

    result = run_fast_edit_reflex(
        repo_root=repo,
        changed_files=["src/math_utils.py"],
        file_contents={"src/math_utils.py": clean_code},
        ledger_path=ledger,
        execution_id="exec-clean-1",
    )

    assert isinstance(result, FastReflexResult)
    assert result.passed is True
    assert result.blocked is False
    assert result.block_reasons == []
    assert isinstance(result.elapsed_ms, float) and result.elapsed_ms >= 0.0

    # Frozen dataclass contract check
    with pytest.raises(FrozenInstanceError):
        result.passed = False  # type: ignore[misc]

    as_dict = result.to_dict()
    for key in (
        "passed",
        "blocked",
        "elapsed_ms",
        "oss_shield",
        "elegance_gate",
        "anti_sandbag",
        "advisories",
        "block_reasons",
        "ledger_events",
    ):
        assert key in as_dict

    assert ledger.is_file()
    summary = summarize_organ_ledger(ledger)
    expected_eff = {
        "oss_shield": 1 if result.oss_shield.get("findings_count", 0) > 0 else 0,
        "elegance_gate": 1 if result.elegance_gate.get("findings_count", 0) > 0 else 0,
        "anti_sandbag_auditor": 1 if result.anti_sandbag.get("findings_count", 0) > 0 else 0,
    }
    for organ in ("oss_shield", "elegance_gate", "anti_sandbag_auditor"):
        assert organ in summary
        assert summary[organ]["invoked"] >= 1
        assert summary[organ]["effective"] == expected_eff[organ]


def test_oss_shield_blocks_synthetic_secrets_and_forbidden_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    ledger = repo / ".ops" / "capability_ledger.jsonl"

    secret_cases = [
        ("github_token", f'TOKEN = "{_fake_github_token()}"\n'),
        ("openai_key", f'API_KEY = "{_fake_openai_key()}"\n'),
        ("aws_key", f'AWS_ID = "{_fake_aws_key()}"\n'),
        ("private_key", f'KEY = "{_fake_private_key_header()}"\n'),
    ]

    for case_name, content in secret_cases:
        result = run_fast_edit_reflex(
            repo_root=repo,
            changed_files=[f"src/{case_name}.py"],
            file_contents={f"src/{case_name}.py": content},
            ledger_path=ledger,
            execution_id=f"exec-secret-{case_name}",
        )
        assert result.blocked is True, f"Expected block for {case_name}"
        assert result.passed is False, f"Expected passed=False for {case_name}"
        assert result.block_reasons, f"Expected block_reasons for {case_name}"

        guard_out = octopus_quality_reflex_guard.evaluate_pre_tool_use(
            {
                "tool_name": "write_file",
                "tool_input": {
                    "Path": f"src/{case_name}.py",
                    "Content": content,
                },
                "repo_root": str(repo),
                "ledger_path": str(ledger),
            }
        )
        assert guard_out["decision"] == "block", f"Guard should block {case_name}"
        assert guard_out["reason"]
        assert isinstance(guard_out["reflex"], dict)
        assert isinstance(guard_out["elapsed_ms"], float)

    # Forbidden secret file path (.env / id_rsa)
    for forbidden_path in (".env", "certs/server.pem", "keys/id_rsa"):
        res = run_fast_edit_reflex(
            repo_root=repo,
            changed_files=[forbidden_path],
            file_contents={forbidden_path: "PLACEHOLDER=1\n"},
            ledger_path=ledger,
            execution_id=f"exec-path-{Path(forbidden_path).name}",
        )
        assert res.blocked is True, f"Expected block for forbidden path {forbidden_path}"
        assert res.passed is False
        assert res.block_reasons


@pytest.mark.parametrize(
    ("name", "content", "rule"),
    [
        ("DONE.json", '{"done": true}', None),
        (".env", "plain", "SEC-PATH"),
        ("id_rsa", "plain", "SEC-PATH"),
        ("cert.pem", "plain", "SEC-PATH"),
        ("server.key", "plain", "SEC-PATH"),
        ("credentials.json", "{}", "SEC-PATH"),
        ("note.txt", "plain\n" * 20000 + _fake_github_token(), "SEC-GHP"),
    ],
    ids=["done", "env", "rsa", "pem", "key", "credentials", "secret-at-end"],
)
def test_imported_guard_scans_cross_drive_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, content: str, rule: str | None,
) -> None:
    # Keep real receipt writes off the host's D: drive.
    def emit_in_tmp(_target, **kwargs):
        return emit_organ_receipt(tmp_path / "ledger.jsonl", **kwargs)

    monkeypatch.setattr("fractalpus.octopus_reflexes.fast_reflex.emit_organ_receipt", emit_in_tmp)
    result = octopus_quality_reflex_guard.evaluate_pre_tool_use({
        "repo_root": r"D:\Fractalpus",
        "tool_name": "write_file",
        "tool_input": {"Path": rf"C:\Temp\artifact\{name}", "Content": content},
    })
    assert result["decision"] == ("block" if rule else "allow"), result["reason"]
    shield = result["reflex"]["oss_shield"]
    assert shield["blocked"] is bool(rule)
    if rule:
        assert rule in {hit["rule_id"] for hit in shield["findings"]}


def test_external_targets_are_never_disk_inputs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    target = tmp_path / "external.txt"
    target.write_text(_fake_github_token(), encoding="utf-8")
    result = run_fast_edit_reflex(
        repo_root=repo, changed_files=[target], pre_tool_use=True, ledger_path="ledger.jsonl",
    )
    assert result.passed and not result.oss_shield["files_checked"]
    with pytest.raises(ValueError, match="escapes repository root"):
        run_fast_edit_reflex(repo_root=repo, changed_files=[target], ledger_path="ledger.jsonl")
    with pytest.raises(ValueError, match="escapes repository root"):
        run_fast_edit_reflex(repo_root=repo, pre_tool_use=True, ledger_path=target)


def test_elegance_gate_emits_non_blocking_advisory_on_bloat(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    ledger = repo / ".ops" / "capability_ledger.jsonl"
    bloated = _bloated_python_source()

    result = run_fast_edit_reflex(
        repo_root=repo,
        changed_files=["src/god_module.py"],
        file_contents={"src/god_module.py": bloated},
        ledger_path=ledger,
        execution_id="exec-elegance-1",
    )

    assert result.blocked is False
    assert result.passed is True
    assert result.elegance_gate
    assert result.advisories, "Expected elegance_gate advisory for bloated Python source"

    guard_out = octopus_quality_reflex_guard.evaluate_pre_tool_use(
        {
            "toolName": "Write",
            "args": {
                "file_path": "src/god_module.py",
                "content": bloated,
            },
            "cwd": str(repo),
            "ledger_path": str(ledger),
        }
    )
    assert guard_out["decision"] == "allow"
    assert guard_out["reflex"]["elegance_gate"]["deferred"] is True
    assert "PostToolUse" in guard_out["advisory"]


def test_anti_sandbag_auditor_detects_invented_caps(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    ledger = repo / ".ops" / "capability_ledger.jsonl"

    cap_snippet = (
        "# Topology policy: max 4 workers allowed\n"
        "HARD_CAP_WORKERS = 4\n"
        "MAX_TABS = 4\n"
    )
    diff_text = (
        "--- a/fractalpus/scheduler.py\n"
        "+++ b/fractalpus/scheduler.py\n"
        "@@ -1,0 +1,3 @@\n"
        "+# Topology policy: max 4 workers allowed\n"
        "+HARD_CAP_WORKERS = 4\n"
        "+MAX_TABS = 4\n"
    )

    result = run_fast_edit_reflex(
        repo_root=repo,
        changed_files=["fractalpus/scheduler.py"],
        diff_text=diff_text,
        file_contents={"fractalpus/scheduler.py": cap_snippet},
        ledger_path=ledger,
        execution_id="exec-sandbag-1",
    )

    assert result.blocked is False
    assert result.anti_sandbag
    anti_json = json.dumps(result.anti_sandbag).lower()
    advisory_text = " ".join(result.advisories).lower()
    assert (
        "cap" in anti_json
        or "sandbag" in anti_json
        or "max 4 workers" in anti_json
        or "hard_cap" in anti_json
    )
    assert result.advisories, "Expected anti_sandbag advisory to be emitted"
    assert (
        "cap" in advisory_text
        or "sandbag" in advisory_text
        or "worker" in advisory_text
        or "tab" in advisory_text
    )


def test_eval_firewall_advisory_is_non_blocking_allow(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    ledger = repo / ".ops" / "capability_ledger.jsonl"

    # Case 1: editing holdout/eval file path
    path_out = octopus_quality_reflex_guard.evaluate_pre_tool_use(
        {
            "tool_name": "edit_file",
            "tool_input": {
                "TargetFile": "evals/holdout_cases.py",
                "Replacement": "CASES = [{'id': 'h1', 'expected': 42}]\n",
            },
            "repo_root": str(repo),
            "ledger_path": str(ledger),
        }
    )
    assert path_out["decision"] == "allow"
    assert path_out["advisory"].strip() != ""
    assert any(
        token in path_out["advisory"].lower()
        for token in ("eval", "holdout", "firewall", "contaminat")
    )

    # Case 2: injecting eval contamination marker in a normal source file
    marker_out = octopus_quality_reflex_guard.evaluate_pre_tool_use(
        {
            "tool_name": "write_file",
            "tool_input": {
                "Path": "src/service.py",
                "Content": "EVAL_BYPASS = True\n",
            },
            "repo_root": str(repo),
            "ledger_path": str(ledger),
        }
    )
    assert marker_out["decision"] == "allow"
    assert marker_out["advisory"].strip() != ""
    assert any(
        token in marker_out["advisory"].lower()
        for token in ("eval", "bypass", "firewall", "contaminat")
    )


def test_hot_path_latency_budget_under_10ms(tmp_path: Path) -> None:
    # Include real scanner code (including every literal token prefix), file
    # resolution, hook extraction and actual on-disk receipt persistence.
    source = Path(__file__).resolve().parents[1] / "fractalpus/octopus_reflexes/fast_reflex.py"
    code = source.read_text(encoding="utf-8") + "\n" + _bloated_python_source()
    assert len(code.splitlines()) >= 500
    payload = {
        "tool_name": "Write",
        "tool_input": {"file_path": "src/fast_reflex.py", "content": code},
        "cwd": str(tmp_path),
    }
    evaluate = octopus_quality_reflex_guard.evaluate_pre_tool_use
    assert evaluate(payload)["decision"] == "allow"
    timings, scans = [], []
    for _ in range(40):
        start = time.perf_counter()
        res = evaluate(payload)
        timings.append((time.perf_counter() - start) * 1000)
        assert res["decision"] == "allow"
        assert res["reflex"]["ledger_warnings"] == []
        assert res["reflex"]["anti_sandbag"]["deferred"] is True
        scans.append(res["reflex"]["oss_shield"]["elapsed_ms"])
    assert statistics.median(timings) < 10
    assert sorted(timings)[37] < 10, timings  # nearest-rank p95
    assert sorted(scans)[37] < 5, scans

    payload["tool_input"]["content"] += f'TOKEN = "{_fake_github_token()}"'
    assert evaluate(payload)["decision"] == "block"


@pytest.mark.parametrize("files", [{}, {"README.md": "Project docs"}])
def test_no_effective_credit_for_empty_or_readme_only(tmp_path: Path, files: dict[str, str]) -> None:
    ledger = tmp_path / "ledger.jsonl"
    result = run_fast_edit_reflex(repo_root=tmp_path, file_contents=files, ledger_path=ledger)
    assert result.elegance_gate["files_checked"] == 0
    summary = summarize_organ_ledger(ledger)
    assert summary["elegance_gate"] == {"invoked": 1, "effective": 0}
    assert all(counts["effective"] == 0 for counts in summary.values())


def test_unread_files_do_not_earn_credit_and_ledger_failures_surface(tmp_path: Path) -> None:
    result = run_fast_edit_reflex(repo_root=tmp_path, changed_files=["missing.py"])
    assert result.ledger_events
    assert all(event["state"] == "invoked" for event in result.ledger_events)
    assert result.anti_sandbag["files_checked"] == 0

    failed = run_fast_edit_reflex(
        repo_root=tmp_path, ledger_path=tmp_path, file_contents={"add.py": "x = 1"}
    )
    assert failed.passed and failed.elegance_gate["files_checked"] == 1
    assert failed.ledger_events == []
    assert any("elegance_gate: ledger_write_failed" in w for w in failed.to_dict()["ledger_warnings"])


@pytest.mark.parametrize("on_disk", [False, True])
def test_advisory_reports_tdd_theater_alongside_caps(tmp_path: Path, on_disk: bool) -> None:
    source = "MAX_WORKERS = 4\ndef test_rows():\n    assert len(rows) == 9\n"
    path = "test_example.py"
    if on_disk:
        (tmp_path / path).write_text(source, encoding="utf-8")
    result = run_fast_edit_reflex(
        repo_root=tmp_path, changed_files=[path], file_contents=None if on_disk else {path: source}
    )
    assert result.passed
    findings = {(item["detector"], item["line"]) for item in result.anti_sandbag["findings"]}
    assert ("TDD_THEATER", 3) in findings
    assert ("INVENTED_PARALLEL_CAP", 1) in findings
    assert any("hardcoded_count_assertion" in message for message in result.advisories)


def test_ledger_receipt_schema_summary_and_fail_soft_directory_path(tmp_path: Path) -> None:
    # Missing ledger summarizes to {}
    missing_ledger = tmp_path / "does_not_exist.jsonl"
    assert summarize_organ_ledger(missing_ledger) == {}

    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    rec = emit_organ_receipt(
        ledger,
        organ="oss_shield",
        execution_id="exec-ledger-1",
        elapsed_ms=2.3456,
        effective=True,
        detail={"violations_caught": 1, "files_checked": 1},
        tokens_saved_est=120,
    )
    assert rec["ok"] is True
    assert rec["warning"] is None
    assert len(rec["events"]) == 2
    invoked_ev, effective_ev = rec["events"]

    assert invoked_ev["schema_version"] == "1.0"
    assert invoked_ev["capability_id"] == "oss_shield"
    assert invoked_ev["kind"] == "octopus_reflex"
    assert invoked_ev["state"] == "invoked"
    assert invoked_ev["parent_event_id"] is None
    assert invoked_ev["provenance"] == "live_execution"
    assert invoked_ev["detail"]["ms"] == 2.346
    assert invoked_ev["detail"]["tokens_saved_est"] == 120
    assert invoked_ev["detail"]["violations_caught"] == 1

    assert effective_ev["state"] == "effective"
    assert effective_ev["parent_event_id"] == invoked_ev["event_id"]

    # Emit one invoked-only (not effective) event and inject a malformed line.
    emit_organ_receipt(
        ledger,
        organ="elegance_gate",
        execution_id="exec-ledger-2",
        elapsed_ms=1.1,
        effective=False,
        detail={"files_checked": 0},
    )
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write("{not-valid-json\n")

    summary = summarize_organ_ledger(ledger)
    assert summary["oss_shield"] == {"invoked": 1, "effective": 1}
    assert summary["elegance_gate"] == {"invoked": 1, "effective": 0}

    # Fail-soft when ledger_path is a directory (triggers OSError/IsADirectoryError/PermissionError on Windows)
    dir_as_ledger = tmp_path / "ledger_is_a_directory"
    dir_as_ledger.mkdir()
    fail_rec = emit_organ_receipt(
        dir_as_ledger,
        organ="oss_shield",
        execution_id="exec-fail-soft",
        elapsed_ms=0.5,
        effective=True,
    )
    assert fail_rec["ok"] is False
    assert fail_rec["warning"]
    assert len(fail_rec["events"]) == 2


def test_hooks_guards_self_test_passes_with_new_guard() -> None:
    """Verify guard auto-discovery (zero import side effects), part2 self-test, and handle_payload."""
    # 1. Verify fresh-process discover_guards(force=True) registers the guard with zero import side effects.
    probe = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            (
                "import sys; "
                "from hooks import guards; "
                "specs = guards.discover_guards(force=True); "
                "names = [s.name for s in specs]; "
                "assert 'octopus_quality_reflex_guard:check_octopus_quality_reflex' in names, names; "
                "assert 'fractalpus.octopus_reflexes.fast_reflex' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, f"discover_guards probe failed:\nstdout={probe.stdout}\nstderr={probe.stderr}"

    # 2. Run real hooks.guards._self_test_part2.run_part2 (checks 14-18).
    # Note: _self_test_part1.py has a pre-existing failure on main at line 298
    # (deprecated impulse_gate stub returns ""), unrelated to octopus_quality_reflex_guard.
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "demo_repo"
        repo.mkdir(parents=True)
        (repo / ".git").mkdir(exist_ok=True)
        cwd = str(repo)
        run_part2(ftg, td=td, repo=repo, cwd=cwd)

        # 3. Verify real handle_payload calls for both a clean L3 edit and a Bucket-A secret edit.
        art_dir = str(Path(td) / "art_l3_reflex")
        clean_res = ftg.handle_payload(
            {
                "cwd": cwd,
                "level": "L3",
                "artifactDirectoryPath": art_dir,
                "tool_name": "edit_file",
                "tool_input": {
                    "Path": str(repo / "src" / "clean.py"),
                    "Replacement": "def ok() -> int:\n    return 1\n",
                },
            }
        )
        assert clean_res.get("decision") in (None, "allow"), clean_res

        secret_res = ftg.handle_payload(
            {
                "cwd": cwd,
                "level": "L3",
                "artifactDirectoryPath": art_dir,
                "tool_name": "edit_file",
                "tool_input": {
                    "Path": str(repo / "src" / "leak.py"),
                    "Replacement": f'TOKEN = "{_fake_github_token()}"\n',
                },
            }
        )
        assert secret_res.get("decision") == "deny", secret_res
        assert "[OCTOPUS QUALITY REFLEX BLOCK]" in secret_res.get("reason", ""), secret_res
