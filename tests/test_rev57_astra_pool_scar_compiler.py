"""Comprehensive behavioral tests for Rev-57 Lane 4:
1. Auto-Scar Compiler (`fractalpus/rsi/scar_compiler.py` + `scripts/scar_harvester.py`)
2. Dual-Engine `gpt-6.3-astra` Pool Activation (`fractalpus/astra_pool/dispatcher.py` + `cli.py`)
3. Shift-Left Astra Pre-PR Verdict & Compiled Scar Gate (`hooks/guard_universal_safety.py`)
4. `fractalpus bus shatter` (`fractalpus/bus/shatter.py` + `fractalpus/commands/bus_cmd.py`)
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest

from fractalpus.astra_pool import cli as astra_cli
from fractalpus.astra_pool import dispatcher as astra_dispatcher
from fractalpus.commands import bus_cmd
from fractalpus.frontier.wave_planner import globs_intersect, normalize_repo_glob
from fractalpus.rsi.scar_compiler import (
    COMPILED_RULES_RELPATH,
    GRAVEYARD_RELPATH,
    CompiledScarRule,
    compile_scars_from_astra_report,
    compile_scars_from_findings,
    evaluate_compiled_scar_rules,
    self_test_scar_rule,
)
from hooks import guard_universal_safety

REPO_ROOT = Path(__file__).resolve().parents[1]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test Runner",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "tag.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        creationflags=_NO_WINDOW,
    )
    return proc.stdout.strip()


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _read_jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _init_git_repo_with_origin_main(root: Path, initial_files: dict[str, str] | None = None) -> str:
    _git(root, "init")
    for rel, content in (initial_files or {"README.md": "# Fixture\n"}).items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(root, "add", "--all")
    _git(root, "commit", "-m", "initial")
    base_sha = _git(root, "rev-parse", "HEAD")
    _git(root, "update-ref", "refs/remotes/origin/main", base_sha)
    _write_json(root / ".ops" / "MISSION.json", {"active_wave": {"wave": "rev57-test"}})
    return base_sha


def _commit_and_write_ci_receipt(root: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(root, "add", "--all")
    _git(root, "commit", "-m", message)
    head_sha = _git(root, "rev-parse", "HEAD")
    _write_json(
        root / ".ops" / "pre_pr_receipts" / f"{head_sha}.json",
        {
            "head_sha": head_sha,
            "all_passed": True,
            "timestamp_utc": "2026-12-26T12:00:00Z",
        },
    )
    return head_sha


# ---------------------------------------------------------------------------
# 1. Auto-Scar Compiler (scar_compiler.py + scripts/scar_harvester.py)
# ---------------------------------------------------------------------------

_SAMPLE_ASTRA_FAIL_REPORT = """\
Verdict: FAIL

1. [P0] Missing creationflags on subprocess.run in `fractalpus/example.py`
Counterexample:
```python
subprocess.run(["git", "status"])
```

2. [P1] Consider decoupling the orchestration loop into two separate phases for long-term readability in `fractalpus/orchestrator.py`.
"""


def test_compile_scars_from_astra_report_promotes_p0_and_routes_judgment(tmp_path: Path) -> None:
    _write_json(tmp_path / ".ops" / "MISSION.json", {"active_wave": {"wave": "rev57-test"}})

    result = compile_scars_from_astra_report(
        _SAMPLE_ASTRA_FAIL_REPORT,
        repo_root=tmp_path,
        source_pr="#2579",
        wave_id="rev57-test",
        created_wave_index=10,
    )

    assert result["verdict"] == "FAIL"
    assert result["findings_count"] == 2
    assert result["promoted_count"] == 1
    assert result["graveyard_count"] == 1
    assert result["rejected_count"] == 0

    rules_file = tmp_path / COMPILED_RULES_RELPATH
    assert rules_file.is_file()
    rules_doc = json.loads(rules_file.read_text(encoding="utf-8"))
    assert len(rules_doc["rules"]) == 1
    rule = rules_doc["rules"][0]
    assert rule["rule_id"].startswith("scar-rule-")
    assert rule["language"] == "python"
    assert rule["kind"] == "ast_predicate"
    assert rule["pattern_or_ast_predicate"] == "ast:call:subprocess.run:missing_kwarg:creationflags"
    assert rule["severity"] == "P0"
    assert 'subprocess.run(["git", "status"])' in rule["counterexample"]
    assert rule["source_pr"] == "#2579"
    assert rule["reason"]
    assert rule["expires_after_waves"] == 5
    assert rule["wave_id"] == "rev57-test"
    assert rule["created_wave_index"] == 10

    graveyard_file = tmp_path / GRAVEYARD_RELPATH
    assert graveyard_file.is_file()
    graveyard_rows = _read_jsonl(graveyard_file)
    assert len(graveyard_rows) == 1
    entry = graveyard_rows[0]
    assert entry["severity"] == "P1"
    assert entry["wave_id"] == "rev57-test"
    assert entry["expires_after_waves"] == 5
    assert entry["trigger_matcher"]["file_globs"] == ["fractalpus/orchestrator.py"]

    ledger_rows = _read_jsonl(tmp_path / ".ops" / "capability_ledger.jsonl")
    compiler_events = [r for r in ledger_rows if r.get("capability_id") == "rsi.scar_compiler"]
    assert len(compiler_events) == 1
    assert compiler_events[0]["state"] == "effective"
    assert compiler_events[0]["detail"]["wave_id"] == "rev57-test"
    assert compiler_events[0]["detail"]["promoted_count"] == 1
    assert compiler_events[0]["detail"]["graveyard_count"] == 1


def test_self_test_gate_rejects_noisy_and_false_positive_rules(tmp_path: Path) -> None:
    noisy_candidates = [
        {
            "severity": "P0",
            "title": "Wildcard regex",
            "language": "python",
            "kind": "regex",
            "pattern_or_ast_predicate": ".*",
            "counterexample": "x = 1",
            "affected_paths": ["pkg/a.py"],
        },
        {
            "severity": "P0",
            "title": "Matches every import",
            "language": "python",
            "kind": "regex",
            "pattern_or_ast_predicate": "import ",
            "counterexample": "import os",
            "affected_paths": ["pkg/b.py"],
        },
        {
            "severity": "P1",
            "title": "Matches every return",
            "language": "python",
            "kind": "regex",
            "pattern_or_ast_predicate": "return ",
            "counterexample": "return value",
            "affected_paths": ["pkg/c.py"],
        },
        {
            "severity": "P0",
            "title": "Matches clean corpus function",
            "language": "python",
            "kind": "regex",
            "pattern_or_ast_predicate": r"safe_helper_call\(",
            "counterexample": "safe_helper_call(1)",
            "affected_paths": ["pkg/d.py"],
        },
    ]
    clean_corpus = [("pkg/clean.py", "def ok():\n    return safe_helper_call(0)\n")]

    for cand in noisy_candidates:
        verdict = self_test_scar_rule(cand, clean_corpus=clean_corpus)
        assert verdict["passed"] is False, f"Noisy candidate was falsely accepted: {cand}"
        assert verdict["rejection_reason"]

    result = compile_scars_from_findings(
        noisy_candidates,
        repo_root=tmp_path,
        source_pr="#2579",
        wave_id="rev57-test",
        clean_corpus=clean_corpus,
    )
    assert result["promoted_count"] == 0
    assert result["rejected_count"] == len(noisy_candidates)
    assert result["graveyard_count"] == len(noisy_candidates)
    assert not (tmp_path / COMPILED_RULES_RELPATH).exists()

    graveyard_rows = _read_jsonl(tmp_path / GRAVEYARD_RELPATH)
    assert len(graveyard_rows) == len(noisy_candidates)
    assert all(row.get("rejection_reason") for row in graveyard_rows)
    assert all(row.get("wave_id") == "rev57-test" for row in graveyard_rows)


def test_evaluate_compiled_scar_rules_speed_clean_and_expiry(tmp_path: Path) -> None:
    compile_res = compile_scars_from_astra_report(
        _SAMPLE_ASTRA_FAIL_REPORT,
        repo_root=tmp_path,
        source_pr="#2579",
        wave_id="rev57-test",
        created_wave_index=10,
    )
    rule_id = compile_res["promoted_rules"][0]["rule_id"]

    target = tmp_path / "fractalpus" / "example.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('import subprocess\nsubprocess.run(["git", "status"])\n', encoding="utf-8")

    # Cold call avoids subprocess/hang (<250ms); warm budget checks min of 5 runs (<15ms).
    cold = evaluate_compiled_scar_rules(["fractalpus/example.py"], repo_root=tmp_path, current_wave_index=10)
    assert cold["passed"] is False
    assert cold["elapsed_ms"] < 250.0
    assert len(cold["violations"]) == 1
    assert cold["violations"][0]["rule_id"] == rule_id
    assert cold["violations"][0]["path"] == "fractalpus/example.py"

    samples: list[float] = []
    for _ in range(5):
        warm = evaluate_compiled_scar_rules(["fractalpus/example.py"], repo_root=tmp_path, current_wave_index=14)
        assert warm["passed"] is False
        assert warm["violations"][0]["rule_id"] == rule_id
        samples.append(warm["elapsed_ms"])
    assert min(samples) < 15.0, f"warm elapsed_ms samples exceeded 15ms: {samples}"

    # 5-wave expiry: at created_wave_index + 5 the rule must expire and not trigger.
    expired = evaluate_compiled_scar_rules(["fractalpus/example.py"], repo_root=tmp_path, current_wave_index=15)
    assert expired["passed"] is True
    assert expired["violations"] == []

    # Clean fixed code passes even while rule is active.
    target.write_text('import subprocess\nsubprocess.run(["git", "status"], creationflags=0)\n', encoding="utf-8")
    clean = evaluate_compiled_scar_rules(["fractalpus/example.py"], repo_root=tmp_path, current_wave_index=10)
    assert clean["passed"] is True
    assert clean["violations"] == []


def test_scar_harvester_compile_rules_cli_end_to_end(tmp_path: Path) -> None:
    report_path = tmp_path / "astra_pr99.md"
    report_path.write_text(_SAMPLE_ASTRA_FAIL_REPORT, encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "scripts" / "scar_harvester.py"),
            "compile-rules",
            "--report",
            str(report_path),
            "--repo-root",
            str(tmp_path),
            "--source-pr",
            "#99",
            "--wave-id",
            "rev57-cli",
        ],
        capture_output=True,
        text=True,
        check=False,
        creationflags=_NO_WINDOW,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["promoted_count"] == 1
    assert payload["graveyard_count"] == 1
    assert payload["wave_id"] == "rev57-cli"
    assert (tmp_path / COMPILED_RULES_RELPATH).is_file()
    rule = CompiledScarRule.from_dict(payload["promoted_rules"][0])
    assert rule.expires_after_waves == 5


# ---------------------------------------------------------------------------
# 2. Full Dual-Engine gpt-6.3-astra Pool Activation
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Real subprocess fake-codex speaking stdin/-o protocol inside a git repo."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo_with_origin_main(repo, {"pkg/app.py": "def base():\n    return 1\n"})
    head_sha = _commit_and_write_ci_receipt(
        repo,
        {
            "pkg/app.py": "def base():\n    return 2\n",
            "pkg/a.py": "A = 1\n",
            "pkg/b.py": "B = 2\n",
        },
        "feat: change app",
    )

    response_file = tmp_path / "codex_response.md"
    spawn_log = tmp_path / "codex_spawns.jsonl"
    child_script = tmp_path / "fake_codex_child.py"
    child_script.write_text(
        """\
import json, os, sys
from pathlib import Path

prompt = sys.stdin.buffer.read().decode("utf-8")
assert sys.argv[1] == "exec" and sys.argv[-1] == "-"
out = Path(sys.argv[sys.argv.index("-o") + 1])
spawn_log = Path(os.environ["FAKE_CODEX_SPAWN_LOG"])
with spawn_log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "prompt_head": prompt[:120]}) + "\\n")
text = Path(os.environ["FAKE_CODEX_RESPONSE_FILE"]).read_text(encoding="utf-8")
out.write_text(text, encoding="utf-8")
""",
        encoding="utf-8",
    )

    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no-user-config.json"))
    monkeypatch.setenv("CODEX_CLI_PATH", sys.executable)
    monkeypatch.setenv("FAKE_CODEX_RESPONSE_FILE", str(response_file))
    monkeypatch.setenv("FAKE_CODEX_SPAWN_LOG", str(spawn_log))
    monkeypatch.setattr(
        astra_dispatcher,
        "resolve_adaptive_concurrency",
        lambda: {"effective_concurrency": 2},
    )

    real_popen = subprocess.Popen

    def launch(argv, *args, **kwargs):
        if Path(argv[0]).resolve() == Path(sys.executable).resolve() and len(argv) > 1 and argv[1] == "exec":
            argv = [sys.executable, "-B", str(child_script), *argv[1:]]
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)

    def set_response(text: str) -> None:
        response_file.write_text(text, encoding="utf-8")

    def spawn_count() -> int:
        if not spawn_log.is_file():
            return 0
        return len(_read_jsonl(spawn_log))

    return {"repo": repo, "head_sha": head_sha, "set_response": set_response, "spawn_count": spawn_count}


def test_astra_audit_pr_pass_writes_receipt_and_effective_ledger(
    fake_codex: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    repo: Path = fake_codex["repo"]
    head_sha: str = fake_codex["head_sha"]
    fake_codex["set_response"]("Verdict: PASS\n\nP0: 0, P1: 0, P2: 0\nNo defects found.\n")

    rc = astra_cli.main(
        ["audit-pr", "--cwd", str(repo), "--base", "origin/main", "--effort", "high", "--json"]
    )
    out = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert out["ok"] is True
    assert out["verdict"] == "PASS"
    assert out["p0_count"] == 0
    assert out["p1_count"] == 0

    receipt_path = repo / ".ops" / "pre_pr_receipts" / f"{head_sha}.astra.json"
    assert receipt_path.is_file()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["head_sha"] == head_sha
    assert receipt["verdict"] == "PASS"
    assert receipt["p0_count"] == 0
    assert receipt["p1_count"] == 0
    assert receipt["wave_id"] == "rev57-test"

    events = _read_jsonl(repo / ".ops" / "capability_ledger.jsonl")
    final_events = [e for e in events if e["capability_id"] == "astra-pool" and e["state"] != "invoked"]
    assert len(final_events) == 1
    assert final_events[0]["state"] == "effective"
    assert final_events[0]["detail"]["wave_id"] == "rev57-test"


def test_astra_audit_pr_fail_compiles_scar_and_exits_one(
    fake_codex: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    repo: Path = fake_codex["repo"]
    head_sha: str = fake_codex["head_sha"]
    fake_codex["set_response"](_SAMPLE_ASTRA_FAIL_REPORT)

    rc = astra_cli.main(
        [
            "audit-pr",
            "--cwd",
            str(repo),
            "--base",
            "origin/main",
            "--source-pr",
            "#2580",
            "--json",
        ]
    )
    out = json.loads(capsys.readouterr().out)

    assert rc == 1
    assert out["ok"] is False
    assert out["verdict"] == "FAIL"
    assert out["p0_count"] >= 1

    receipt_path = repo / ".ops" / "pre_pr_receipts" / f"{head_sha}.astra.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["verdict"] == "FAIL"
    assert receipt["p0_count"] >= 1
    assert receipt["wave_id"] == "rev57-test"

    rules_path = repo / COMPILED_RULES_RELPATH
    assert rules_path.is_file()
    rules = json.loads(rules_path.read_text(encoding="utf-8"))["rules"]
    assert len(rules) == 1
    assert rules[0]["source_pr"] == "#2580"

    events = _read_jsonl(repo / ".ops" / "capability_ledger.jsonl")
    final_events = [e for e in events if e["capability_id"] == "astra-pool" and e["state"] != "invoked"]
    assert len(final_events) == 1
    assert final_events[0]["state"] == "effective"
    assert final_events[0]["detail"]["wave_id"] == "rev57-test"
    assert final_events[0]["detail"]["verdict"] == "FAIL"


def test_astra_audit_pr_unknown_verdict_emits_terminal_run_not_effective(
    fake_codex: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    repo: Path = fake_codex["repo"]
    head_sha: str = fake_codex["head_sha"]
    fake_codex["set_response"](
        "I skimmed the branch and noticed some stylistic ideas, without issuing any decision.\n"
    )

    rc = astra_cli.main(
        ["audit-pr", "--cwd", str(repo), "--base", "origin/main", "--json"]
    )
    out = json.loads(capsys.readouterr().out)

    assert rc == 1
    assert out["verdict"] == "UNKNOWN"

    receipt_path = repo / ".ops" / "pre_pr_receipts" / f"{head_sha}.astra.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["verdict"] == "UNKNOWN"
    assert receipt["wave_id"] == "rev57-test"

    events = _read_jsonl(repo / ".ops" / "capability_ledger.jsonl")
    final_events = [e for e in events if e["capability_id"] == "astra-pool" and e["state"] != "invoked"]
    assert len(final_events) == 1
    assert final_events[0]["state"] == "terminal_run"
    assert final_events[0]["detail"]["wave_id"] == "rev57-test"


def test_bus_launch_engine_astra_rejects_overlap_and_runs_disjoint(
    fake_codex: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    repo: Path = fake_codex["repo"]
    fake_codex["set_response"]("Verdict: PASS\nCompleted challenger task.\n")

    overlap_manifest = repo / "overlap_manifest.json"
    _write_json(
        overlap_manifest,
        {
            "conversations": [
                {"slot": "lane-a", "owned_globs": ["pkg/**"], "brief_markdown": "edit pkg"},
                {"slot": "lane-b", "owned_globs": ["pkg/app.py"], "brief_markdown": "edit app"},
            ]
        },
    )
    rc_overlap = bus_cmd._dispatch_bus(
        ["launch", "--engine", "astra", "--manifest", str(overlap_manifest), "--repo-root", str(repo)]
    )
    err_overlap = capsys.readouterr().err
    assert rc_overlap == 2
    assert "overlap" in err_overlap.lower()
    assert fake_codex["spawn_count"]() == 0
    assert not (repo / ".ops" / "capability_ledger.jsonl").exists()

    disjoint_manifest = repo / "disjoint_manifest.json"
    _write_json(
        disjoint_manifest,
        {
            "conversations": [
                {"slot": "lane-a", "owned_globs": ["pkg/a.py"], "brief_markdown": "refine a"},
                {"slot": "lane-b", "owned_globs": ["pkg/b.py"], "brief_markdown": "refine b"},
            ]
        },
    )
    rc_disjoint = bus_cmd._dispatch_bus(
        ["launch", "--engine", "astra", "--manifest", str(disjoint_manifest), "--repo-root", str(repo)]
    )
    out_disjoint = json.loads(capsys.readouterr().out)
    assert rc_disjoint == 0
    assert out_disjoint["ok"] is True
    assert out_disjoint["wave_id"] == "rev57-test"
    assert fake_codex["spawn_count"]() == 2

    events = _read_jsonl(repo / ".ops" / "capability_ledger.jsonl")
    effective_slots = {
        e["detail"]["slot"]
        for e in events
        if e["capability_id"] == "astra-pool" and e["state"] == "effective"
    }
    assert effective_slots == {"lane-a", "lane-b"}
    assert all(e["detail"]["wave_id"] == "rev57-test" for e in events if e["capability_id"] == "astra-pool")


# ---------------------------------------------------------------------------
# 3. Shift-Left Astra Pre-PR Verdict & Compiled Scar Gate
# ---------------------------------------------------------------------------


def test_shift_left_astra_gate_decisions_and_config_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_SKIP_PRE_PR_GATE", raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no-user-config.json"))

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo_with_origin_main(repo)

    # Doc-only PR (>30 .md LOC) without .astra.json -> allow
    _commit_and_write_ci_receipt(repo, {"docs/guide.md": "documentation line\n" * 40}, "docs: add guide")
    doc_res = guard_universal_safety.evaluate_command("gh pr create --title docs", cwd=str(repo))
    assert doc_res["decision"] == "allow", doc_res

    # Non-doc Python PR (>30 .py LOC)
    code_sha = _commit_and_write_ci_receipt(
        repo,
        {"pkg/feature.py": "VALUE = 1\n" * 35},
        "feat: add feature",
    )
    astra_receipt = repo / ".ops" / "pre_pr_receipts" / f"{code_sha}.astra.json"
    wrong_sha = "0" * 40
    base_pass = {
        "head_sha": code_sha,
        "verdict": "PASS",
        "p0_count": 0,
        "p1_count": 0,
        "timestamp_utc": "2026-12-26T12:00:00Z",
    }

    # Missing .astra.json -> deny
    assert guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))["decision"] == "deny"

    # Wrong/stale SHA -> deny
    _write_json(astra_receipt, {**base_pass, "head_sha": wrong_sha})
    assert guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))["decision"] == "deny"

    # verdict FAIL -> deny
    _write_json(astra_receipt, {**base_pass, "verdict": "FAIL"})
    assert guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))["decision"] == "deny"

    # verdict PASS with p0_count=1 -> deny
    _write_json(astra_receipt, {**base_pass, "p0_count": 1})
    assert guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))["decision"] == "deny"

    # SHA-matched PASS with p0=0, p1=0 -> allow
    _write_json(astra_receipt, base_pass)
    pass_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert pass_res["decision"] == "allow", pass_res

    # Config override require_shift_left_astra=false without .astra.json -> allow
    astra_receipt.unlink()
    _write_json(repo / ".ops" / "fractalpus.json", {"pre_pr": {"require_shift_left_astra": False}})
    override_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert override_res["decision"] == "allow", override_res


def test_compiled_scar_rules_block_ast_and_generic_regex_with_passing_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_SKIP_PRE_PR_GATE", raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no-user-config.json"))

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo_with_origin_main(repo)

    code_sha = _commit_and_write_ci_receipt(
        repo,
        {
            "pkg/runner.py": (
                "import subprocess\n"
                + ("STEP = 1\n" * 30)
                + 'subprocess.run(["echo", "hi"])\n'
            ),
            "pkg/notes.txt": "FORBIDDEN_GENERIC_TOKEN_XYZ\n",
        },
        "feat: runner and notes",
    )
    _write_json(
        repo / ".ops" / "pre_pr_receipts" / f"{code_sha}.astra.json",
        {
            "head_sha": code_sha,
            "verdict": "PASS",
            "p0_count": 0,
            "p1_count": 0,
            "timestamp_utc": "2026-12-26T12:00:00Z",
        },
    )

    rules_file = repo / COMPILED_RULES_RELPATH
    # 1. Python AST predicate blocks even with valid CI + Astra PASS receipts.
    _write_json(
        rules_file,
        {
            "rules": [
                {
                    "rule_id": "AST-SCAR-01",
                    "language": "python",
                    "kind": "ast_predicate",
                    "severity": "P0",
                    "active": True,
                    "affected_globs": ["**/*.py"],
                    "reason": "creationflags required",
                    "pattern_or_ast_predicate": "ast:call:subprocess.run:missing_kwarg:creationflags",
                }
            ]
        },
    )
    ast_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert ast_res["decision"] == "deny"
    assert "AST-SCAR-01" in ast_res["reason"]
    assert "pkg/runner.py" in ast_res["reason"]

    # 2. Generic regex rule (`language="generic"`) blocks non-Python files too.
    _write_json(
        rules_file,
        {
            "rules": [
                {
                    "rule_id": "GEN-SCAR-02",
                    "language": "generic",
                    "kind": "regex",
                    "severity": "P1",
                    "active": True,
                    "affected_globs": [],
                    "reason": "forbidden generic marker",
                    "pattern_or_ast_predicate": "FORBIDDEN_GENERIC_TOKEN_XYZ",
                }
            ]
        },
    )
    gen_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert gen_res["decision"] == "deny"
    assert "GEN-SCAR-02" in gen_res["reason"]
    assert "pkg/notes.txt" in gen_res["reason"]

    # 3. Clean commit without violations passes with receipts.
    clean_sha = _commit_and_write_ci_receipt(
        repo,
        {
            "pkg/runner.py": (
                "import subprocess\n"
                + ("STEP = 1\n" * 30)
                + 'subprocess.run(["echo", "hi"], creationflags=0)\n'
            ),
            "pkg/notes.txt": "clean marker\n",
        },
        "fix: clean runner and notes",
    )
    _write_json(
        repo / ".ops" / "pre_pr_receipts" / f"{clean_sha}.astra.json",
        {
            "head_sha": clean_sha,
            "verdict": "PASS",
            "p0_count": 0,
            "p1_count": 0,
            "timestamp_utc": "2026-12-26T12:00:00Z",
        },
    )
    clean_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert clean_res["decision"] == "allow", clean_res


def test_hook_isolation_canary_strict_all_probes_pass() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-m",
            "fractalpus.hook_isolation_canary",
            "--strict",
            "--plugin-root",
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        check=False,
        creationflags=_NO_WINDOW,
    )
    if proc.returncode != 0 and "No module named" in proc.stderr:
        # `-I -S` disables site-packages so `-m` cannot locate editable installs;
        # invoke the canary script directly — the canary itself runs every hook under `-I -S -B`.
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(REPO_ROOT / "fractalpus" / "hook_isolation_canary.py"),
                "--strict",
                "--plugin-root",
                str(REPO_ROOT),
            ],
            capture_output=True,
            text=True,
            check=False,
            creationflags=_NO_WINDOW,
        )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report = json.loads(proc.stdout)
    assert report["ok"] is True
    assert report["isolated"] is True
    assert report["violations"] == []
    assert len(report["probes"]) == 5
    assert all(p["ok"] is True for p in report["probes"])


# ---------------------------------------------------------------------------
# 4. fractalpus bus shatter
# ---------------------------------------------------------------------------


def test_bus_shatter_compiles_disjoint_manifest_and_ledger_receipts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_git_repo_with_origin_main(
        tmp_path,
        {
            "pkg/alpha.py": "def alpha(x: int) -> int:\n    return x + 1\n",
            "pkg/beta.py": "def beta(x: int) -> int:\n    return x * 2\n",
            "pkg/gamma.py": "def gamma(x: int) -> int:\n    return x - 3\n",
        },
    )
    manifest_out = tmp_path / f"manifest-{uuid.uuid4().hex[:8]}.json"

    rc = bus_cmd._dispatch_bus(
        [
            "shatter",
            "--epic",
            "2579",
            "--scope",
            "pkg/*.py",
            "--out",
            str(manifest_out),
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    out = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert out["ok"] is True
    assert manifest_out.is_file()

    manifest = json.loads(manifest_out.read_text(encoding="utf-8"))
    assert manifest["metadata"]["wave_id"] == "rev57-test"
    convs = manifest["conversations"]
    assert len(convs) >= 1

    # Verify pairwise disjointness across all generated lanes.
    for i in range(len(convs)):
        globs_i = [normalize_repo_glob(g) for g in convs[i].get("owned_globs", [])]
        for j in range(i + 1, len(convs)):
            globs_j = [normalize_repo_glob(g) for g in convs[j].get("owned_globs", [])]
            for gi in globs_i:
                for gj in globs_j:
                    assert not globs_intersect(gi, gj), f"Overlap between {gi} and {gj}"

    events = _read_jsonl(tmp_path / ".ops" / "capability_ledger.jsonl")
    wc_events = [e for e in events if e.get("capability_id") == "wave_compiler" and e.get("state") != "invoked"]
    voi_events = [e for e in events if e.get("capability_id") == "voi_planner" and e.get("state") != "invoked"]
    assert len(wc_events) == 1
    assert len(voi_events) == 1
    assert wc_events[0]["detail"]["wave_id"] == "rev57-test"
    assert voi_events[0]["detail"]["wave_id"] == "rev57-test"
    assert wc_events[0]["state"] == "effective"


def test_bus_shatter_rejects_path_traversal_fail_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = bus_cmd._dispatch_bus(
        [
            "shatter",
            "--epic",
            "2579",
            "--scope",
            "../outside.py",
            "--repo-root",
            str(tmp_path),
            "--json",
        ]
    )
    err = capsys.readouterr().err
    assert rc == 2
    assert ".." in err or "traversal" in err.lower()
