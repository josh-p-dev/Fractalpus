"""Comprehensive behavioral tests for Rev-57 Lane 4:
1. Auto-Scar Compiler (`fractalpus/rsi/scar_compiler.py` + `scripts/scar_harvester.py`)
2. Dual-Engine `gpt-6.3-astra` Pool Activation (`fractalpus/astra_pool/dispatcher.py` + `cli.py`)
3. Shift-Left Astra Pre-PR Verdict & Compiled Scar Gate (`hooks/guard_universal_safety.py`)
4. `fractalpus bus shatter` (`fractalpus/bus/shatter.py` + `fractalpus/commands/bus_cmd.py`)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from fractalpus.architect import wave_compiler
from fractalpus.astra_pool import cli as astra_cli
from fractalpus.astra_pool import dispatcher as astra_dispatcher
from fractalpus.board_cells.glob_overlap import (
    globs_may_overlap as globs_intersect,
)
from fractalpus.board_cells.glob_overlap import (
    normalize_owned_glob as normalize_repo_glob,
)
from fractalpus.commands import bus_cmd
from fractalpus.rsi import scar_compiler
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
            "executed_checks": 1,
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


@pytest.mark.parametrize(("scope", "inside", "mission"), [
    ("scripts/*.py", "scripts/foo.py", {"wave_index": 57}),
    ("hooks/**/*.py", "hooks/nested/foo.py", {"active_wave": {"revision": "rev57"}}),
])
def test_named_wave_scar_enforces_only_markdown_scope(
    tmp_path: Path, scope: str, inside: str, mission: dict,
) -> None:
    outside = "tests/example.py"
    code = "subprocess.run(args)\n"
    head = _init_git_repo_with_origin_main(tmp_path, {inside: code, outside: code})
    _write_json(tmp_path / ".ops" / "MISSION.json", mission)
    result = compile_scars_from_astra_report(
        f"Verdict: FAIL\n1. [P0] Missing creationflags in `{scope}`\n"
        "Counterexample: `subprocess.run(args)`\n",
        repo_root=tmp_path, wave_id="release-alpha",
    )
    rule, = result["promoted_rules"]
    assert rule["affected_globs"] == [scope]
    assert rule["created_wave_index"] == 57
    checked = evaluate_compiled_scar_rules([outside, inside], repo_root=tmp_path)
    assert [v["path"] for v in checked["violations"]] == [inside]
    check = guard_universal_safety._evaluate_compiled_scar_rules_stdlib
    assert check(tmp_path, [outside], head) is None
    violation = check(tmp_path, [inside], head)
    assert violation and f"{inside}:1" in violation
    _write_json(tmp_path / ".ops" / "MISSION.json", {"revision": 62})
    assert check(tmp_path, [inside], head) is None


@pytest.mark.parametrize("scope", [
    "../scripts/*.py", "scripts/../*.py", "/abs/*.py", "C:/outside/*.py",
    "D:/other/**/*.py", "../", "unresolved",
])
def test_unresolved_markdown_scope_never_becomes_global(tmp_path: Path, scope: str) -> None:
    result = compile_scars_from_astra_report(
        f"Verdict: FAIL\n1. [P0] Missing creationflags\nScope: `{scope}`\n"
        "Counterexample: `subprocess.run(args)`\n",
        repo_root=tmp_path,
    )
    assert result["promoted_count"] == 0
    entry, = _read_jsonl(tmp_path / GRAVEYARD_RELPATH)
    assert entry["rejection_reason"] == "unresolved scope"


def test_type_only_imports_are_exempt_in_compiler_and_hook(tmp_path: Path) -> None:
    files = {
        "hooks/typed.py": "if TYPE_CHECKING:\n    import fractalpus\n",
        "hooks/qualified.py": "if typing.TYPE_CHECKING:\n    import fractalpus\n",
        "hooks/runtime.py": "import fractalpus\n",
        "hooks/otherwise.py": "if TYPE_CHECKING:\n    pass\nelse:\n    import fractalpus\n",
    }
    head = _init_git_repo_with_origin_main(tmp_path, files)
    compile_scars_from_astra_report(
        "Verdict: FAIL\n1. [P0] Eager hook import in `hooks/**/*.py`\n"
        "Counterexample: `import fractalpus`\n",
        repo_root=tmp_path,
    )
    checked = evaluate_compiled_scar_rules(list(files), repo_root=tmp_path)
    expected = {"hooks/runtime.py": 1, "hooks/otherwise.py": 4}
    assert {v["path"]: v["line"] for v in checked["violations"]} == expected
    for path in files:
        violation = guard_universal_safety._evaluate_compiled_scar_rules_stdlib(tmp_path, [path], head)
        if path in expected:
            assert violation and f"{path}:{expected[path]}" in violation
        else:
            assert violation is None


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


@pytest.mark.parametrize(("report", "expected"), [
    ("I skimmed the branch without issuing any decision.\n", "UNKNOWN"),
    ("Test results\nPASS: unit tests.\n", "UNKNOWN"),
    ("PASS: unit tests.\n", "UNKNOWN"),
    ("Test results\nVerdict: PASS\n", "UNKNOWN"),
    ("Verdict: PASS\n[P0] Lost an update", "FAIL"),
    ("Verdict: PASS\nP1: 1", "FAIL"),
    ("Verdict: PASS\nP0: 0, P1: 0, P2: 1", "PASS"),
])
def test_astra_audit_gate_requires_explicit_opening_pass(report: str, expected: str) -> None:
    assert astra_dispatcher.parse_astra_audit_report(report)["verdict"] == expected


def test_astra_audit_preserves_recursive_globs() -> None:
    parsed = astra_dispatcher.parse_astra_audit_report("Verdict: FAIL\n[P1] Broken in pkg/**/*.py")
    assert parsed["findings"][0]["affected_paths"] == ["pkg/**/*.py"]


def test_astra_audit_pr_unknown_verdict_emits_terminal_run_not_effective(
    fake_codex: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    repo: Path = fake_codex["repo"]
    head_sha: str = fake_codex["head_sha"]
    fake_codex["set_response"]("Verdict: UNKNOWN\nPASS: unit tests.\n")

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
    base_sha = _init_git_repo_with_origin_main(repo)
    _write_json(repo / ".ops" / "fractalpus.json", {"pre_pr": {"require_shift_left_astra": True}})
    monkeypatch.setattr(
        guard_universal_safety.shutil,
        "which",
        lambda name: "/usr/bin/codex" if "codex" in name.lower() else None,
    )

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
        "base_sha": base_sha,
        "merge_base_sha": base_sha,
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

    # Missing base_sha and merge_base_sha -> deny
    _write_json(astra_receipt, {k: v for k, v in base_pass.items() if k not in ("base_sha", "merge_base_sha")})
    missing_base_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert missing_base_res["decision"] == "deny"
    assert "missing base_sha" in missing_base_res["reason"]

    # Empty diff (`audit-pr --base HEAD` -> base_sha == head_sha) -> deny
    _write_json(astra_receipt, {**base_pass, "base_sha": code_sha, "merge_base_sha": ""})
    empty_diff_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert empty_diff_res["decision"] == "deny"
    assert "empty diff base==HEAD" in empty_diff_res["reason"]

    # Mismatched base_sha -> deny
    _write_json(astra_receipt, {**base_pass, "base_sha": wrong_sha, "merge_base_sha": ""})
    mismatch_base_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert mismatch_base_res["decision"] == "deny"
    assert "mismatched base_sha" in mismatch_base_res["reason"]

    # Mismatched merge_base_sha -> deny
    _write_json(astra_receipt, {**base_pass, "merge_base_sha": wrong_sha})
    mismatch_mb_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert mismatch_mb_res["decision"] == "deny"
    assert "mismatched merge_base_sha" in mismatch_mb_res["reason"]

    # verdict FAIL -> deny
    _write_json(astra_receipt, {**base_pass, "verdict": "FAIL"})
    assert guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))["decision"] == "deny"

    # verdict PASS with p0_count=1 -> deny
    _write_json(astra_receipt, {**base_pass, "p0_count": 1})
    assert guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))["decision"] == "deny"

    # SHA-matched PASS with base_sha only (matching dispatcher.py format) -> allow
    _write_json(astra_receipt, {k: v for k, v in base_pass.items() if k != "merge_base_sha"})
    base_only_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert base_only_res["decision"] == "allow", base_only_res

    # SHA-matched PASS with p0=0, p1=0 -> allow
    _write_json(astra_receipt, base_pass)
    pass_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert pass_res["decision"] == "allow", pass_res

    # Config override require_shift_left_astra=false without .astra.json -> allow
    astra_receipt.unlink()
    _write_json(repo / ".ops" / "fractalpus.json", {"pre_pr": {"require_shift_left_astra": False}})
    override_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert override_res["decision"] == "allow", override_res


def test_pr_gate_binds_diff_and_receipt_to_explicit_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_SKIP_PRE_PR_GATE", raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no-user-config.json"))
    release = _init_git_repo_with_origin_main(tmp_path)
    _write_json(tmp_path / ".ops" / "fractalpus.json", {"pre_pr": {"require_shift_left_astra": True}})
    monkeypatch.setattr(
        guard_universal_safety.shutil,
        "which",
        lambda name: "/usr/bin/codex" if "codex" in name.lower() else None,
    )
    _git(tmp_path, "update-ref", "refs/remotes/origin/release", release)
    head = _commit_and_write_ci_receipt(tmp_path, {"feature.py": "VALUE = 1\n" * 100}, "feature")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", head)

    def gate(args: str) -> dict:
        return guard_universal_safety.evaluate_command(f"gh pr create {args}", cwd=str(tmp_path))

    assert gate("--title test")["decision"] == "allow"
    assert gate("--base missing")["decision"] == "deny"
    for args in ("--base release", "--base=release", "-B release", "-B=release"):
        result = gate(args)
        assert result["decision"] == "deny" and "origin/release" in result["reason"]
    receipt = tmp_path / ".ops" / "pre_pr_receipts" / f"{head}.astra.json"
    passed = {
        "head_sha": head, "base_ref": "origin/release", "base_sha": release,
        "merge_base_sha": release, "verdict": "PASS", "p0_count": 0, "p1_count": 0,
        "timestamp_utc": "2026-12-26T12:00:00Z",
    }
    for field, wrong in (("base_ref", "origin/main"), ("base_sha", head), ("merge_base_sha", head)):
        _write_json(receipt, {**passed, field: wrong})
        rejected = gate("--base release")
        assert rejected["decision"] == "deny" and field in rejected["reason"]
    _write_json(receipt, passed)
    assert gate('--base "release"')["decision"] == "allow"


def test_compiled_scar_rules_block_ast_and_generic_regex_with_passing_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_SKIP_PRE_PR_GATE", raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no-user-config.json"))

    repo = tmp_path / "repo"
    repo.mkdir()
    base_sha = _init_git_repo_with_origin_main(repo)
    _write_json(repo / ".ops" / "fractalpus.json", {"pre_pr": {"require_shift_left_astra": True}})
    monkeypatch.setattr(
        guard_universal_safety.shutil,
        "which",
        lambda name: "/usr/bin/codex" if "codex" in name.lower() else None,
    )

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
            "base_sha": base_sha,
            "merge_base_sha": base_sha,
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
            "base_sha": base_sha,
            "merge_base_sha": base_sha,
            "verdict": "PASS",
            "p0_count": 0,
            "p1_count": 0,
            "timestamp_utc": "2026-12-26T12:00:00Z",
        },
    )
    clean_res = guard_universal_safety.evaluate_command("gh pr create --title feat", cwd=str(repo))
    assert clean_res["decision"] == "allow", clean_res


def test_compiled_scar_hook_reads_committed_head_blobs_not_working_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_SKIP_PRE_PR_GATE", raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no-user-config.json"))

    repo = tmp_path / "repo"
    repo.mkdir()
    base_sha = _init_git_repo_with_origin_main(repo)
    _write_json(repo / ".ops" / "fractalpus.json", {"pre_pr": {"require_shift_left_astra": True}})
    monkeypatch.setattr(
        guard_universal_safety.shutil,
        "which",
        lambda name: "/usr/bin/codex" if "codex" in name.lower() else None,
    )

    bad_sha = _commit_and_write_ci_receipt(
        repo,
        {"pkg/check.py": ("STEP = 1\n" * 35) + "assert False\n"},
        "feat: commit violating assert False",
    )
    _write_json(
        repo / ".ops" / "pre_pr_receipts" / f"{bad_sha}.astra.json",
        {
            "head_sha": bad_sha,
            "base_sha": base_sha,
            "merge_base_sha": base_sha,
            "verdict": "PASS",
            "p0_count": 0,
            "p1_count": 0,
            "timestamp_utc": "2026-12-26T12:00:00Z",
        },
    )
    _write_json(
        repo / COMPILED_RULES_RELPATH,
        {
            "rules": [
                {
                    "rule_id": "AST-ASSERT-FALSE",
                    "language": "python",
                    "kind": "ast_predicate",
                    "severity": "P0",
                    "active": True,
                    "affected_globs": ["**/*.py"],
                    "reason": "no assert False",
                    "pattern_or_ast_predicate": "ast:assert_false",
                }
            ]
        },
    )

    # Unstaged dirty correction in working tree MUST NOT bypass committed HEAD violation.
    target = repo / "pkg" / "check.py"
    target.write_text(("STEP = 1\n" * 35) + "assert True\n", encoding="utf-8")
    dirty_res = guard_universal_safety.evaluate_command("gh pr create --title dirty", cwd=str(repo))
    assert dirty_res["decision"] == "deny", dirty_res
    assert "AST-ASSERT-FALSE" in dirty_res["reason"]

    # Missing/unlinked working-tree file MUST NOT bypass committed HEAD violation.
    target.unlink()
    missing_res = guard_universal_safety.evaluate_command("gh pr create --title missing", cwd=str(repo))
    assert missing_res["decision"] == "deny", missing_res
    assert "AST-ASSERT-FALSE" in missing_res["reason"]

    # A committed deletion (file absent in HEAD) is skipped cleanly and allowed.
    _git(repo, "rm", "-f", "pkg/check.py")
    _git(repo, "commit", "-m", "chore: remove violating file")
    deleted_sha = _git(repo, "rev-parse", "HEAD")
    _write_json(
        repo / ".ops" / "pre_pr_receipts" / f"{deleted_sha}.json",
        {"head_sha": deleted_sha, "all_passed": True, "executed_checks": 1, "timestamp_utc": "2026-12-26T12:00:00Z"},
    )
    _write_json(
        repo / ".ops" / "pre_pr_receipts" / f"{deleted_sha}.astra.json",
        {
            "head_sha": deleted_sha,
            "base_sha": base_sha,
            "merge_base_sha": base_sha,
            "verdict": "PASS",
            "p0_count": 0,
            "p1_count": 0,
            "timestamp_utc": "2026-12-26T12:00:00Z",
        },
    )
    deleted_res = guard_universal_safety.evaluate_command("gh pr create --title removed", cwd=str(repo))
    assert deleted_res["decision"] == "allow", deleted_res


def test_compiled_scar_hook_enforces_wave_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_SKIP_PRE_PR_GATE", raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no-user-config.json"))

    repo = tmp_path / "repo"
    repo.mkdir()
    base_sha = _init_git_repo_with_origin_main(repo)
    _write_json(repo / ".ops" / "fractalpus.json", {"pre_pr": {"require_shift_left_astra": True}})
    monkeypatch.setattr(
        guard_universal_safety.shutil,
        "which",
        lambda name: "/usr/bin/codex" if "codex" in name.lower() else None,
    )

    code_sha = _commit_and_write_ci_receipt(
        repo,
        {"pkg/expire.py": ("STEP = 1\n" * 35) + "assert False\n"},
        "feat: expiring rule target",
    )
    _write_json(
        repo / ".ops" / "pre_pr_receipts" / f"{code_sha}.astra.json",
        {
            "head_sha": code_sha,
            "base_sha": base_sha,
            "merge_base_sha": base_sha,
            "verdict": "PASS",
            "p0_count": 0,
            "p1_count": 0,
            "timestamp_utc": "2026-12-26T12:00:00Z",
        },
    )
    _write_json(
        repo / COMPILED_RULES_RELPATH,
        {
            "rules": [
                {
                    "rule_id": "EXPIRE-SCAR-10",
                    "language": "python",
                    "kind": "ast_predicate",
                    "severity": "P0",
                    "active": True,
                    "affected_globs": ["**/*.py"],
                    "reason": "no assert False",
                    "pattern_or_ast_predicate": "ast:assert_false",
                    "wave_id": "rev10",
                    "created_wave_index": 10,
                    "expires_after_waves": 5,
                }
            ]
        },
    )

    # Wave 14 (14 - 10 = 4 < 5): rule is active -> deny.
    _write_json(repo / ".ops" / "MISSION.json", {"active_wave": {"wave": "rev14"}})
    active_res = guard_universal_safety.evaluate_command("gh pr create --title wave14", cwd=str(repo))
    assert active_res["decision"] == "deny", active_res
    assert "EXPIRE-SCAR-10" in active_res["reason"]

    # Wave 15 (15 - 10 = 5 >= 5): rule is expired -> allow.
    _write_json(repo / ".ops" / "MISSION.json", {"active_wave": {"wave": "rev15"}})
    expired_res = guard_universal_safety.evaluate_command("gh pr create --title wave15", cwd=str(repo))
    assert expired_res["decision"] == "allow", expired_res


def test_compiled_scar_extension_parity_across_compiler_and_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_SKIP_PRE_PR_GATE", raising=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no-user-config.json"))

    # Every language & extension supported by scar_compiler._EXTENSIONS must be in hook _SCAR_SUFFIXES.
    for lang, exts in scar_compiler._EXTENSIONS.items():
        assert lang in guard_universal_safety._SCAR_SUFFIXES, f"Missing language {lang!r} in hook"
        expected_suffixes = {f".{ext}" for ext in exts}
        hook_suffixes = set(guard_universal_safety._SCAR_SUFFIXES[lang])
        assert expected_suffixes.issubset(hook_suffixes), (
            f"Extension mismatch for {lang!r}: missing {expected_suffixes - hook_suffixes}"
        )

    repo = tmp_path / "repo"
    repo.mkdir()
    base_sha = _init_git_repo_with_origin_main(repo)
    _write_json(repo / ".ops" / "fractalpus.json", {"pre_pr": {"require_shift_left_astra": True}})
    monkeypatch.setattr(
        guard_universal_safety.shutil,
        "which",
        lambda name: "/usr/bin/codex" if "codex" in name.lower() else None,
    )

    mts_sha = _commit_and_write_ci_receipt(
        repo,
        {"pkg/view.mts": ("export const v = 1;\n" * 35) + "export const out = unreliable(input);\n"},
        "feat: add view.mts",
    )
    _write_json(
        repo / ".ops" / "pre_pr_receipts" / f"{mts_sha}.astra.json",
        {
            "head_sha": mts_sha,
            "base_sha": base_sha,
            "merge_base_sha": base_sha,
            "verdict": "PASS",
            "p0_count": 0,
            "p1_count": 0,
            "timestamp_utc": "2026-12-26T12:00:00Z",
        },
    )
    _write_json(
        repo / COMPILED_RULES_RELPATH,
        {
            "rules": [
                {
                    "rule_id": "TS-MTS-01",
                    "language": "typescript",
                    "kind": "regex",
                    "severity": "P1",
                    "active": True,
                    "affected_globs": ["pkg/**"],
                    "reason": "avoid unreliable() in TypeScript",
                    "pattern_or_ast_predicate": r"\bunreliable\(",
                    "counterexample": "unreliable(input)",
                    "source_pr": "#2583",
                }
            ]
        },
    )

    compiler_res = evaluate_compiled_scar_rules(["pkg/view.mts"], repo_root=repo)
    assert compiler_res["passed"] is False, compiler_res
    assert any(v["rule_id"] == "TS-MTS-01" and v["path"] == "pkg/view.mts" for v in compiler_res["violations"])

    hook_res = guard_universal_safety.evaluate_command("gh pr create --title mts", cwd=str(repo))
    assert hook_res["decision"] == "deny", hook_res
    assert "TS-MTS-01" in hook_res["reason"]
    assert "pkg/view.mts" in hook_res["reason"]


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
    probe_names = {p["name"] for p in report["probes"]}
    assert {
        "benign_command",
        "benign_edit",
        "secret_command",
        "forbidden_write",
        "session_start",
    }.issubset(probe_names)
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


@pytest.mark.parametrize("scope", ["pkg/a.py", "pkg/a*.py"])
def test_bus_shatter_publishes_only_scoped_files(
    tmp_path: Path, scope: str, capsys: pytest.CaptureFixture[str]
) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "a.py").write_text("a = 1\n", encoding="utf-8")
    (pkg / "b.py").write_text("b = 2\n", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    board = tmp_path / "board.json"
    rc = bus_cmd._dispatch_bus([
        "shatter", "--repo-root", str(tmp_path), "--scope", scope, "--json",
        "--out", str(manifest), "--board-plan-out", str(board),
    ])
    report = json.loads(capsys.readouterr().out)
    assert rc == 0, report.get("error")
    lane, = json.loads(manifest.read_bytes())["conversations"]
    issue, = json.loads(board.read_bytes())["epics"][0]["sub_issues"]
    assert lane["owned_globs"] == issue["owned_globs"] == ["pkg/a.py"]
    assert report["micro_lanes"][0]["owned_globs"] == ["pkg/a.py"]
    brief = Path(lane["brief_file"]).read_text(encoding="utf-8")
    assert brief == lane["brief_markdown"] == issue["body"]
    assert "pkg/**" not in brief and "pkg/b.py" not in brief


def test_bus_shatter_rejects_unserialized_fallback_import(tmp_path: Path) -> None:
    from fractalpus.bus.shatter import shatter_wave

    # The compiler resolves this import by unique stem, outside the AST cone graph.
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/lib.py").write_text("def lib(): return 4\n", encoding="utf-8")
    (tmp_path / "__init__.py").write_text(
        "import sys\nsys.path.insert(0, 'pkg')\nfrom lib import lib\n", encoding="utf-8"
    )
    report = shatter_wave(tmp_path, dry_run=True)
    assert report["stage2_cone_audit"]["safe_for_parallel_dispatch"] is True
    assert report["ok"] is False
    assert "inter-lane import" in report["error"] and "pkg/lib.py" in report["error"]


@pytest.mark.parametrize("scope", [None, ["missing.py"]])
def test_bus_shatter_withholds_both_outputs_on_failure(
    tmp_path: Path, scope: list[str] | None
) -> None:
    from fractalpus.bus.shatter import shatter_wave

    # The barrel and its leaf stay in separate lanes despite the import edge.
    (tmp_path / "__init__.py").write_text("from .lib import lib\n", encoding="utf-8")
    (tmp_path / "lib.py").write_text("def lib(): return 4\n", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    board = tmp_path / "board.json"
    manifest.write_bytes(b'{"old": "manifest"}\r\n')
    board.write_bytes(b'{"old": "board"}\r\n')
    for preview in (True, False):
        report = shatter_wave(
            tmp_path, scope=scope, out_manifest=manifest, board_plan_out=board, dry_run=preview,
        )
        assert report["ok"] is False
        if scope is None:
            assert report["disjoint_verified"] is True
            assert report["stage2_cone_audit"]["safe_for_parallel_dispatch"] is False
            assert "safe_for_parallel_dispatch" in report["error"]
        else:
            assert "no valid lanes" in report["error"]
        assert manifest.read_bytes() == b'{"old": "manifest"}\r\n'
        assert board.read_bytes() == b'{"old": "board"}\r\n'
        assert not any(report["written_artifacts"].values())
    assert report["shatter_ledger_receipts"]["wave_compiler"]["final_state"] == "terminal_run"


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


# ---------------------------------------------------------------------------
# 5. Astra P1 Regression Tests (#2, #3, #5, #6, #7, #8, #9, #12, #13)
# ---------------------------------------------------------------------------


def test_astra_manifest_audit_pr_slot_does_not_write_pre_pr_receipt(
    fake_codex: dict,
) -> None:
    """P1 #2: Only audit_pr_worktree() may issue .astra.json receipts (not a colliding manifest slot)."""
    repo: Path = fake_codex["repo"]
    head_sha: str = fake_codex["head_sha"]
    expected_merge_base = _git(repo, "merge-base", "origin/main", "HEAD").lower()
    receipt_path = repo / ".ops" / "pre_pr_receipts" / f"{head_sha}.astra.json"
    fake_codex["set_response"]("Verdict: PASS\n\nP0: 0, P1: 0, P2: 0\nClean.\n")

    manifest_path = repo / "audit_slot_manifest.json"
    _write_json(
        manifest_path,
        {
            "conversations": [
                {
                    "slot": "audit-pr",
                    "mode": "audit",
                    "owned_globs": [],
                    "brief_markdown": "general read-only audit",
                }
            ]
        },
    )

    manifest_res = astra_cli.dispatch_bus_manifest_to_astra(manifest_path, repo_root=repo)
    assert manifest_res["ok"] is True
    assert manifest_res["missions"][0]["verdict"] == "PASS"
    assert not receipt_path.exists()

    pool_res = astra_dispatcher.run_astra_pool(
        [
            astra_dispatcher.AstraMissionSpec(
                slot="audit-pr",
                mode="audit",
                cwd=".",
                prompt="read-only audit via pool",
            )
        ],
        repo_root=repo,
    )
    assert pool_res["ok"] is True
    assert not receipt_path.exists()

    audit_res = astra_dispatcher.audit_pr_worktree(repo, base="origin/main")
    assert audit_res["ok"] is True
    assert receipt_path.is_file()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["head_sha"] == head_sha
    assert receipt["base_sha"] == receipt["base_sha"].lower() == expected_merge_base
    assert receipt["merge_base_sha"] == receipt["merge_base_sha"].lower() == expected_merge_base


def test_astra_manifest_mode_preservation_and_rejection(fake_codex: dict) -> None:
    """P1 #3: Preserve review mode; reject unknown modes and read_only+challenger conflicts upfront."""
    repo: Path = fake_codex["repo"]
    fake_codex["set_response"]("Verdict: PASS\nReview complete.\n")

    review_manifest = repo / "review_manifest.json"
    _write_json(
        review_manifest,
        {
            "conversations": [
                {
                    "slot": "review-lane",
                    "mode": "review",
                    "owned_globs": [],
                    "brief_markdown": "review only",
                }
            ]
        },
    )
    dry_res = astra_cli.dispatch_bus_manifest_to_astra(review_manifest, repo_root=repo, dry_run=True)
    assert dry_res["ok"] is True
    assert dry_res["missions"][0]["mode"] == "review"

    live_res = astra_cli.dispatch_bus_manifest_to_astra(review_manifest, repo_root=repo)
    assert live_res["ok"] is True
    assert live_res["missions"][0]["mode"] == "review"
    assert fake_codex["spawn_count"]() == 1

    bogus_manifest = repo / "bogus_mode_manifest.json"
    _write_json(
        bogus_manifest,
        {
            "conversations": [
                {
                    "slot": "bad-mode",
                    "mode": "bogus",
                    "owned_globs": ["pkg/a.py"],
                    "brief_markdown": "invalid mode",
                }
            ]
        },
    )
    with pytest.raises(ValueError, match="Unsupported Astra mission mode"):
        astra_cli.dispatch_bus_manifest_to_astra(bogus_manifest, repo_root=repo)
    assert fake_codex["spawn_count"]() == 1

    conflict_manifest = repo / "conflict_mode_manifest.json"
    _write_json(
        conflict_manifest,
        {
            "conversations": [
                {
                    "slot": "conflict-lane",
                    "mode": "challenger",
                    "read_only": True,
                    "owned_globs": ["pkg/a.py"],
                    "brief_markdown": "contradictory flags",
                }
            ]
        },
    )
    with pytest.raises(ValueError, match="incompatible"):
        astra_cli.dispatch_bus_manifest_to_astra(conflict_manifest, repo_root=repo)
    assert fake_codex["spawn_count"]() == 1


def test_astra_pool_blocks_tracked_reports_before_dispatch(
    fake_codex: dict, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    repo = fake_codex["repo"]
    rel = "fractalpus/astra_pool/cli.py"
    target = repo / rel
    target.parent.mkdir(parents=True)
    target.write_text("original", encoding="utf-8")
    _git(repo, "add", "--", rel)
    fake_codex["set_response"]("Verdict: PASS\n")
    mission = {"slot": "audit", "mode": "audit", "cwd": ".", "prompt": "Audit changes", "output_path": rel}
    manifest = tmp_path / "manifest.json"
    _write_json(manifest, {"missions": [mission]})
    args = ["run", "--manifest", str(manifest), "--repo-root", str(repo), "--json"]
    for flags in (["--dry-run"], []):
        assert astra_cli.main([*args, *flags]) == 1
        assert "tracked" in json.loads(capsys.readouterr().out)["error"]

    mission["output_path"] = str(target)
    with pytest.raises(ValueError, match="tracked"):
        astra_dispatcher.run_astra_pool([astra_dispatcher.AstraMissionSpec(**mission)], repo_root=repo)
    assert fake_codex["spawn_count"]() == 0
    assert target.read_text(encoding="utf-8") == "original"

    external = tmp_path / "report.md"
    mission["output_path"] = str(external)
    _write_json(manifest, {"missions": [mission]})
    assert astra_cli.main(args) == 0
    assert external.read_text(encoding="utf-8") == "Verdict: PASS\n"


@pytest.mark.parametrize("mode", ["challenger", "audit", "review", "builder"])
def test_astra_pool_prerequisite_requires_success_and_applicable_verdict(mode: str) -> None:
    satisfied = astra_dispatcher._is_dependency_satisfied
    success = {"mode": mode, "ok": True, "exit_code": 0}
    assert satisfied({**success, "verdict": "PASS"})
    for verdict in ("FAIL", "ERROR", "UNKNOWN"):
        assert not satisfied({**success, "verdict": verdict})
    for verdict in ("", None):
        assert satisfied({**success, "verdict": verdict}) is (mode == "builder")
    assert not satisfied({"mode": mode, "ok": True, "verdict": "PASS"})
    assert not satisfied({"mode": mode, "ok": False, "exit_code": 0, "verdict": "PASS"})
    assert not satisfied({"mode": mode, "ok": True, "exit_code": 1, "verdict": "PASS"})


def test_astra_pool_failed_challenger_verdict_blocks_dependent(fake_codex: dict) -> None:
    fake_codex["set_response"]("Verdict: FAIL\n")
    result = astra_dispatcher.run_astra_pool([
        astra_dispatcher.AstraMissionSpec(
            "first", "challenger", ".", "Check the change", owned_globs=["pkg/a.py"],
        ),
        astra_dispatcher.AstraMissionSpec(
            "second", "audit", ".", "Review the change", depends_on=["first"],
        ),
    ], repo_root=fake_codex["repo"])
    first, second = result["missions"]
    assert first["ok"] is True and first["exit_code"] == 0 and first["verdict"] == "FAIL"
    assert result["ok"] is False and second["skipped"] is True
    assert second["error"] == "prerequisite failed: first"
    assert fake_codex["spawn_count"]() == 1


def test_astra_pool_depends_on_dag_ordering_failure_blocking_and_cycles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #5: Enforce depends_on DAG order, block dependents on failure, and reject cycles/unknown deps."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo_with_origin_main(repo, {"pkg/a.py": "A = 1\n", "pkg/b.py": "B = 2\n"})

    events_log = tmp_path / "dag_events.jsonl"
    child_script = tmp_path / "dag_fake_codex.py"
    child_script.write_text(
        """\
import json, os, sys, time
from pathlib import Path

prompt = sys.stdin.buffer.read().decode("utf-8")
out = Path(sys.argv[sys.argv.index("-o") + 1])
log = Path(os.environ["DAG_EVENTS_LOG"])
slot = "lane-a" if "MARKER_LANE_A" in prompt else "lane-b"
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"event": f"{slot}:start"}) + "\\n")
if slot == "lane-a":
    time.sleep(0.05)
mode = os.environ.get("DAG_LANE_A_MODE", "pass")
if slot == "lane-a" and mode == "fail":
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": f"{slot}:fail"}) + "\\n")
    sys.exit(1)
out.write_text(f"Verdict: PASS\\nCompleted {slot}.\\n", encoding="utf-8")
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"event": f"{slot}:end"}) + "\\n")
""",
        encoding="utf-8",
    )

    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no-user-config.json"))
    monkeypatch.setenv("CODEX_CLI_PATH", sys.executable)
    monkeypatch.setenv("DAG_EVENTS_LOG", str(events_log))
    monkeypatch.setattr(
        astra_dispatcher,
        "resolve_adaptive_concurrency",
        lambda: {"effective_concurrency": 4},
    )

    real_popen = subprocess.Popen

    def launch(argv, *args, **kwargs):
        if Path(argv[0]).resolve() == Path(sys.executable).resolve() and len(argv) > 1 and argv[1] == "exec":
            argv = [sys.executable, "-B", str(child_script), *argv[1:]]
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)

    # (c) Cycle and unknown dependency rejected upfront before any spawn.
    cycle_specs = [
        astra_dispatcher.AstraMissionSpec(
            slot="lane-a", mode="challenger", cwd=".", owned_globs=["pkg/a.py"],
            prompt="MARKER_LANE_A", depends_on=["lane-b"],
        ),
        astra_dispatcher.AstraMissionSpec(
            slot="lane-b", mode="challenger", cwd=".", owned_globs=["pkg/b.py"],
            prompt="MARKER_LANE_B", depends_on=["lane-a"],
        ),
    ]
    with pytest.raises(ValueError, match="Circular dependency"):
        astra_dispatcher.run_astra_pool(cycle_specs, repo_root=repo)
    assert not events_log.exists()

    unknown_specs = [
        astra_dispatcher.AstraMissionSpec(
            slot="lane-b", mode="challenger", cwd=".", owned_globs=["pkg/b.py"],
            prompt="MARKER_LANE_B", depends_on=["does-not-exist"],
        ),
    ]
    with pytest.raises(ValueError, match="unknown dependency"):
        astra_dispatcher.run_astra_pool(unknown_specs, repo_root=repo)
    assert not events_log.exists()

    # (a) Dependent lane-b runs strictly AFTER lane-a finishes.
    ordered_specs = [
        astra_dispatcher.AstraMissionSpec(
            slot="lane-b", mode="challenger", cwd=".", owned_globs=["pkg/b.py"],
            prompt="MARKER_LANE_B", depends_on=["lane-a"],
        ),
        astra_dispatcher.AstraMissionSpec(
            slot="lane-a", mode="challenger", cwd=".", owned_globs=["pkg/a.py"],
            prompt="MARKER_LANE_A",
        ),
    ]
    monkeypatch.setenv("DAG_LANE_A_MODE", "pass")
    pass_res = astra_dispatcher.run_astra_pool(ordered_specs, repo_root=repo)
    assert pass_res["ok"] is True
    events = [row["event"] for row in _read_jsonl(events_log)]
    assert events.index("lane-a:end") < events.index("lane-b:start"), events

    # (b) When prerequisite lane-a fails, lane-b is NOT spawned and is marked skipped=True, ok=False.
    events_log.unlink()
    monkeypatch.setenv("DAG_LANE_A_MODE", "fail")
    fail_res = astra_dispatcher.run_astra_pool(ordered_specs, repo_root=repo)
    assert fail_res["ok"] is False
    by_slot = {m["slot"]: m for m in fail_res["missions"]}
    assert by_slot["lane-a"]["ok"] is False
    assert by_slot["lane-b"]["skipped"] is True
    assert by_slot["lane-b"]["ok"] is False
    fail_events = [row["event"] for row in _read_jsonl(events_log)]
    assert all(not ev.startswith("lane-b:") for ev in fail_events), fail_events


def test_bus_launch_astra_resolves_manifest_once_from_caller_cwd(
    fake_codex: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """P1 #6: Relative --manifest resolves once against caller CWD, not re-resolved against --repo-root."""
    repo: Path = fake_codex["repo"]
    fake_codex["set_response"]("Verdict: PASS\nCompleted.\n")

    caller_dir = tmp_path / "caller_dir"
    caller_dir.mkdir()
    _write_json(
        caller_dir / "manifest.json",
        {
            "conversations": [
                {"slot": "from-caller", "owned_globs": ["pkg/a.py"], "brief_markdown": "caller manifest"}
            ]
        },
    )
    _write_json(
        repo / "manifest.json",
        {
            "conversations": [
                {"slot": "from-repo", "owned_globs": ["pkg/b.py"], "brief_markdown": "repo manifest"}
            ]
        },
    )

    monkeypatch.chdir(caller_dir)
    rc = bus_cmd._dispatch_bus(
        ["launch", "--engine", "astra", "--manifest", "manifest.json", "--repo-root", str(repo)]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["ok"] is True
    assert [m["slot"] for m in out["missions"]] == ["from-caller"]
    assert fake_codex["spawn_count"]() == 1


def test_bus_shatter_to_astra_launch_cross_directory_propagates_root_and_wave(
    fake_codex: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """P1 #7: Shatter manifest launched from another directory targets repo A and propagates wave_id."""
    repo: Path = fake_codex["repo"]
    fake_codex["set_response"]("Verdict: PASS\nCross-dir lane done.\n")
    _write_json(repo / ".ops" / "MISSION.json", {"active_wave": {"wave": "rev57-cross-dir"}})

    manifest_out = tmp_path / f"shatter-{uuid.uuid4().hex[:8]}.json"
    rc = bus_cmd._dispatch_bus(
        [
            "shatter",
            "--epic",
            "2583",
            "--scope",
            "pkg/*.py",
            "--out",
            str(manifest_out),
            "--repo-root",
            str(repo),
            "--json",
        ]
    )
    shatter_out = json.loads(capsys.readouterr().out)
    assert rc == 0, shatter_out
    manifest = json.loads(manifest_out.read_text(encoding="utf-8"))
    assert manifest["repo_root"] == str(repo.resolve())
    assert manifest["wave_id"] == "rev57-cross-dir"

    other_dir = tmp_path / "elsewhere"
    other_dir.mkdir()
    monkeypatch.chdir(other_dir)

    res = astra_cli.dispatch_bus_manifest_to_astra(manifest_out)
    assert res["ok"] is True
    assert res["wave_id"] == "rev57-cross-dir"
    assert all(Path(m["cwd"]).resolve() == repo.resolve() for m in res["missions"])
    assert not (other_dir / ".ops" / "capability_ledger.jsonl").exists()

    ledger_rows = _read_jsonl(repo / ".ops" / "capability_ledger.jsonl")
    astra_events = [e for e in ledger_rows if e.get("capability_id") == "astra-pool"]
    assert astra_events
    assert all(e["detail"]["wave_id"] == "rev57-cross-dir" for e in astra_events)


def test_bus_shatter_failed_compile_preserves_out_and_emits_terminal_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """P1 #8: Failed wave compilation preserves existing --out, exits non-zero, and records terminal_run."""
    _init_git_repo_with_origin_main(tmp_path, {"pkg/alpha.py": "def alpha():\n    return 1\n"})
    manifest_out = tmp_path / "existing_manifest.json"
    sentinel = '{"sentinel": "preserve-existing-manifest"}\n'
    manifest_out.write_text(sentinel, encoding="utf-8")

    def fake_compile_parallel_wave(*args, **kwargs):
        return {
            "ok": False,
            "disjoint_verified": True,
            "lane_count": 1,
            "voi_selected_count": 1,
            "bus_launch_manifest": {
                "conversations": [
                    {"slot": "lane-1", "owned_globs": ["pkg/alpha.py"], "brief_markdown": "alpha"}
                ]
            },
        }

    monkeypatch.setattr(wave_compiler, "compile_parallel_wave", fake_compile_parallel_wave)

    rc = bus_cmd._dispatch_bus(
        [
            "shatter",
            "--epic",
            "2583",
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
    assert rc != 0
    assert out["ok"] is False
    assert manifest_out.read_text(encoding="utf-8") == sentinel

    events = _read_jsonl(tmp_path / ".ops" / "capability_ledger.jsonl")
    wc_final = [e for e in events if e.get("capability_id") == "wave_compiler" and e.get("state") != "invoked"]
    voi_final = [e for e in events if e.get("capability_id") == "voi_planner" and e.get("state") != "invoked"]
    assert len(wc_final) == 1 and wc_final[0]["state"] == "terminal_run"
    assert len(voi_final) == 1 and voi_final[0]["state"] == "terminal_run"


def test_scar_compiler_routes_external_win_path_and_behavior_calls_to_graveyard(
    tmp_path: Path,
) -> None:
    """P1 #9: External Windows paths and behavior-dependent calls like service.get() route to graveyard."""
    repo_ext = tmp_path / "repo_ext"
    repo_ext.mkdir()
    _write_json(repo_ext / ".ops" / "MISSION.json", {"active_wave": {"wave": "rev57-test"}})

    external_report = (
        "Verdict: FAIL\n\n"
        "1. [P1] Stale cache lookup in `D:\\other_repo\\src\\service.py:85` calling `service.get()`\n"
        "Counterexample:\n"
        "```python\n"
        "service.get()\n"
        "```\n"
    )
    ext_res = compile_scars_from_astra_report(
        external_report,
        repo_root=repo_ext,
        source_pr="#2583",
        wave_id="rev57-test",
    )
    assert ext_res["promoted_count"] == 0
    assert ext_res["graveyard_count"] == 1
    assert not (repo_ext / COMPILED_RULES_RELPATH).exists()

    unrelated = repo_ext / "unrelated.py"
    unrelated.write_text("result = service.get()\n", encoding="utf-8")
    eval_res = evaluate_compiled_scar_rules(["unrelated.py"], repo_root=repo_ext)
    assert eval_res["passed"] is True
    assert eval_res["violations"] == []

    repo_in = tmp_path / "repo_in"
    repo_in.mkdir()
    _write_json(repo_in / ".ops" / "MISSION.json", {"active_wave": {"wave": "rev57-test"}})
    in_repo_report = (
        "Verdict: FAIL\n\n"
        "1. [P1] Stale cache lookup in `src/service.py:85` calling `service.get()`\n"
        "Counterexample:\n"
        "```python\n"
        "service.get()\n"
        "```\n"
    )
    in_res = compile_scars_from_astra_report(
        in_repo_report,
        repo_root=repo_in,
        source_pr="#2583",
        wave_id="rev57-test",
    )
    assert in_res["promoted_count"] == 0
    assert in_res["graveyard_count"] == 1
    assert not (repo_in / COMPILED_RULES_RELPATH).exists()


def test_scar_harvester_mixed_format_p0_p1_preserved_with_compile_rules(
    tmp_path: Path,
) -> None:
    """P1 #12: Mixed unnumbered P0 under ## P0 and numbered P1 under ## P1 both survive --compile-rules."""
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    (reports_dir / "astra_pr42.md").write_text(
        """\
Verdict: FAIL

## P0
Missing lease teardown in `fractalpus/lease.py` allows stale input execution after abort.

## P1
1. [P1] Missing creationflags on subprocess.run in `fractalpus/runner.py`
Counterexample:
```python
subprocess.run(["git", "status"])
```
""",
        encoding="utf-8",
    )
    out_jsonl = tmp_path / "scars.jsonl"
    rules_out = tmp_path / "compiled_rules.json"

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "scripts" / "scar_harvester.py"),
            "--input-dir",
            str(reports_dir),
            "--out",
            str(out_jsonl),
            "--format",
            "jsonl",
            "--repo-root",
            str(tmp_path),
            "--rules-out",
            str(rules_out),
            "--compile-rules",
        ],
        capture_output=True,
        text=True,
        check=False,
        creationflags=_NO_WINDOW,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    rows = _read_jsonl(out_jsonl)
    severities = {row["severity"] for row in rows}
    assert {"P0", "P1"}.issubset(severities), rows
    assert any(row["severity"] == "P0" and "fractalpus/lease.py" in row["affected_paths"] for row in rows), rows
    assert any(row["severity"] == "P1" and "fractalpus/runner.py" in row["affected_paths"] for row in rows), rows


def test_scar_harvester_merge_existing_compile_rules_preserves_verified_id(
    tmp_path: Path,
) -> None:
    """P1 #13: Reharvesting a verified PR #7 finding with --merge-existing --compile-rules keeps one verified ID."""
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    (reports_dir / "astra_pr7.md").write_text(
        """\
Verdict: FAIL

1. [P0] Missing creationflags on subprocess.run in `fractalpus/example.py`
Counterexample:
```python
subprocess.run(["git", "status"])
```
""",
        encoding="utf-8",
    )
    out_jsonl = tmp_path / "scars.jsonl"
    rules_out = tmp_path / "compiled_rules.json"

    # Prior to title-path extraction, the body supplied no affected paths.
    verified_id = "cd03f8aeb8ce14d2"
    prior = {
        "id": verified_id,
        "source_pr": "#7",
        "verdict": "FAIL",
        "severity": "P0",
        "title": "Missing creationflags on subprocess.run in `fractalpus/example.py`",
        "counterexample": 'Counterexample: ```python subprocess.run(["git", "status"]) ```',
        "expected_behavior": "Use creationflags.",
        "category": "general",
        "affected_paths": [],
        "status": "verified",
    }
    out_jsonl.write_text(json.dumps(prior) + "\n", encoding="utf-8")

    # Reharvest with --merge-existing --compile-rules: must keep the single verified ID and not re-promote.
    reharvest_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "scripts" / "scar_harvester.py"),
            "--input-dir",
            str(reports_dir),
            "--out",
            str(out_jsonl),
            "--format",
            "jsonl",
            "--repo-root",
            str(tmp_path),
            "--rules-out",
            str(rules_out),
            "--merge-existing",
            "--compile-rules",
        ],
        capture_output=True,
        text=True,
        check=False,
        creationflags=_NO_WINDOW,
    )
    assert reharvest_proc.returncode == 0, reharvest_proc.stderr or reharvest_proc.stdout
    merged_rows = _read_jsonl(out_jsonl)
    assert len(merged_rows) == 1, merged_rows
    assert merged_rows[0]["id"] == verified_id
    assert merged_rows[0]["status"] == "verified"
    assert not rules_out.exists() or not json.loads(rules_out.read_text(encoding="utf-8")).get("rules")


def _load_scar_harvester():
    cached = sys.modules.get("scripts.scar_harvester")
    if cached is not None and hasattr(cached, "harvester_main"):
        return cached
    import importlib.util

    script_path = REPO_ROOT / "scripts" / "scar_harvester.py"
    spec = importlib.util.spec_from_file_location("scripts.scar_harvester", script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load scripts.scar_harvester from {script_path}")
    prev = sys.modules.get("scripts.scar_harvester")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["scripts.scar_harvester"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        if prev is None:
            sys.modules.pop("scripts.scar_harvester", None)
        else:
            sys.modules["scripts.scar_harvester"] = prev
        raise
    return mod


def _compile_harvested_receipt(tmp_path: Path, verdict: str, scope: str) -> list[dict]:
    harvester_main = _load_scar_harvester().harvester_main

    receipt = tmp_path / "astra_pr7.md"
    receipt.write_text(
        f"Verdict: {verdict}\n\n"
        f"1. [P1] Missing creationflags on subprocess.run in `{scope}`\n"
        "This would fail on Windows.\n"
        'Counterexample:\n```python\nsubprocess.run(["git", "status"])\n```\n',
        encoding="utf-8",
    )
    scars = tmp_path / "scars.jsonl"
    assert harvester_main([
        "--input-dir", str(receipt), "--out", str(scars), "--format", "jsonl",
        "--repo-root", str(tmp_path), "--compile-rules", "--strict",
    ]) == 0
    return _read_jsonl(scars)


def test_scar_harvester_explicit_pass_beats_would_fail(tmp_path: Path) -> None:
    rows = _compile_harvested_receipt(tmp_path, "PASS", "fractalpus/example.py")
    assert [row["verdict"] for row in rows] == ["PASS"]
    assert not (tmp_path / COMPILED_RULES_RELPATH).exists()
    assert not (tmp_path / GRAVEYARD_RELPATH).exists()


@pytest.mark.parametrize("scope", [
    "D:/other/fractalpus/example.py", "/other/fractalpus/example.py",
    "../fractalpus/example.py", "D:/other tree/fractalpus/example.py", "sibling",
])
def test_scar_harvester_rejects_external_scope_before_sanitizing(tmp_path: Path, scope: str) -> None:
    compile_rules_from_records = _load_scar_harvester().compile_rules_from_records

    if scope == "sibling":
        scope = (tmp_path.parent / "other/fractalpus/example.py").as_posix()
    rows = _compile_harvested_receipt(tmp_path, "FAIL", scope)
    assert [row["affected_paths"] for row in rows] == [[]]
    assert not (tmp_path / COMPILED_RULES_RELPATH).exists()
    [event] = _read_jsonl(tmp_path / GRAVEYARD_RELPATH)
    assert event["rejection_reason"] == "unresolved scope"
    assert not event["owned_globs"]
    assert scope not in json.dumps([rows, event])
    # A later compilation without the original report must also fail closed.
    replay = compile_rules_from_records(rows, repo_root=tmp_path)
    assert replay["promoted_count"] == 0
    assert replay["graveyard_count"] == 1


def test_scar_harvester_merge_rechecks_previously_stripped_scope(tmp_path: Path) -> None:
    harvester_main = _load_scar_harvester().harvester_main

    scars = tmp_path / "scars.jsonl"
    scars.write_text(json.dumps({
        "id": "af14456aca28bdca", "source_pr": "#8", "verdict": "FAIL",
        "severity": "P1", "status": "open", "category": "general",
        "title": "Missing creationflags on subprocess.run in `D:/other/fractalpus/example.py`",
        "counterexample": 'subprocess.run(["git", "status"])',
        "expected_behavior": "Use creationflags.",
        "affected_paths": ["fractalpus/example.py"],
    }) + "\n", encoding="utf-8")
    assert harvester_main([
        "--out", str(scars), "--format", "jsonl", "--repo-root", str(tmp_path),
        "--compile-rules", "--merge-existing", "--strict",
    ]) == 0
    assert not (tmp_path / COMPILED_RULES_RELPATH).exists()
    [event] = _read_jsonl(tmp_path / GRAVEYARD_RELPATH)
    assert event["rejection_reason"] == "unresolved scope"
    assert "D:/other" not in scars.read_text(encoding="utf-8")


@pytest.mark.parametrize("scope", ["fractalpus/*.py", "fractalpus/example.py", "hooks/**/*.py"])
def test_scar_harvester_preserves_local_scope(tmp_path: Path, scope: str) -> None:
    raw = (tmp_path / scope).as_posix() if "*" not in scope else scope
    rows = _compile_harvested_receipt(tmp_path, "FAIL", raw)
    assert [row["affected_paths"] for row in rows] == [[scope]]
    [rule] = json.loads((tmp_path / COMPILED_RULES_RELPATH).read_text(encoding="utf-8"))["rules"]
    assert rule["affected_globs"] == [scope]
