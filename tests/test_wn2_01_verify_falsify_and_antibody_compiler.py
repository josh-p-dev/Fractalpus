"""Behavioral tests for WN2-01: verify-falsify CLI & Astra/Graveyard antibody compiler."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.commands import discover_commands, register_all_commands
from fractalpus.commands.verify_falsify_cmd import (
    COMMAND_SPEC,
    cmd_verify_falsify,
    run_counterfactual_probes,
)
from fractalpus.graveyard_cells.astra_antibody_compiler import (
    AntibodyFinding,
    AntibodyRuleV1,
    CompilationResult,
    build_decision_telemetry,
    compile_antibodies,
    compile_astra_findings,
    compile_graveyard_scars,
    emit_verify_falsify_telemetry,
    evaluate_antibodies,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _iso_utc(delta_days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=delta_days)).isoformat()


def _init_git_repo(repo: Path, initial_files: dict[str, str]) -> None:
    subprocess.run(
        ["git", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@fractalpus.local"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Fractalpus Test"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    for rel_path, content in initial_files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(
        ["git", "add", "."],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _commit_changes(repo: Path, files: dict[str, str], message: str = "feature commit") -> None:
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(
        ["git", "add", "."],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "commit", "-m", message],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


class TestAstraAndGraveyardCompilation:
    """Requirement 1: Astra findings (all formats) + graveyard scars compile with Reason + Expiry."""

    def test_compile_astra_list_of_dicts(self) -> None:
        findings = [
            {
                "id": "ASTRA-001",
                "severity": "P0",
                "title": "Dynamic eval() call on untrusted input",
                "reason": "Remote code execution via eval()",
                "pattern": "eval(",
            },
            {
                "id": "ASTRA-002",
                "severity": "p1",
                "title": "Subprocess shell=True injection",
                "reason": "Shell injection via subprocess.run(..., shell=True)",
                "pattern": "subprocess.run(..., shell=True)",
            },
            {
                "id": "ASTRA-003",
                "severity": "P2",
                "title": "Minor style nit",
                "reason": "Non-blocking P2 note",
            },
        ]
        result = compile_astra_findings(findings)
        assert isinstance(result, CompilationResult)
        assert result.active_rules
        assert {r.severity for r in result.active_rules} == {"P0", "P1"}
        assert result.malformed_entries_skipped == 0
        for rule in result.active_rules:
            assert isinstance(rule, AntibodyRuleV1)
            assert rule.source == "astra"
            assert rule.severity in {"P0", "P1"}
            assert rule.reason.strip() != ""
            assert rule.expires_at.strip() != ""
            assert not rule.is_expired()

    def test_compile_astra_dict_wrapper_and_json_string(self) -> None:
        payload = {
            "findings": [
                {
                    "id": "ASTRA-DICT-1",
                    "severity": "P0",
                    "title": "Avoid bare except blocks",
                    "reason": "Bare except swallows SystemExit and KeyboardInterrupt",
                    "ast_predicate": "bare_except",
                }
            ]
        }
        from_dict = compile_astra_findings(payload)
        assert len(from_dict.active_rules) == 1
        assert from_dict.active_rules[0].ast_predicate == "bare_except"

        from_json = compile_astra_findings(json.dumps(payload))
        assert len(from_json.active_rules) == 1
        assert from_json.active_rules[0].rule_id == from_dict.active_rules[0].rule_id

    def test_compile_astra_markdown_p0_p1_block(self) -> None:
        md = (
            "## Astra Falsification Report\n"
            "- **P0**: Unsafe `eval(` execution in parser pipeline\n"
            "- **P1**: `pickle.load` deserialization on untrusted bytes\n"
            "- **P2**: Consider renaming helper variable\n"
        )
        result = compile_astra_findings(md)
        assert len(result.active_rules) >= 2
        severities = {r.severity for r in result.active_rules}
        assert severities <= {"P0", "P1"}
        for rule in result.active_rules:
            assert rule.reason.strip() != ""
            assert rule.expires_at.strip() != ""
            assert not rule.is_expired()

    def test_compile_graveyard_scars_with_malformed_lines(self, tmp_path: Path) -> None:
        graveyard = tmp_path / "graveyard.jsonl"
        lines = [
            json.dumps(
                {
                    "rule_id": "SCAR-EVAL-01",
                    "severity": "P0",
                    "ast_predicate": "call:eval",
                    "reason": "eval() caused sandbox escape in PR #42",
                    "expires_at": _iso_utc(30),
                }
            ),
            "{not valid json at all",
            "",
            json.dumps(
                {
                    "rule_id": "SCAR-REGEX-02",
                    "severity": "P1",
                    "pattern": r"LEGACY_UNSAFE_TOKEN",
                    "reason": "Legacy token must not reappear",
                    "expires_at": _iso_utc(45),
                    "file_globs": ["*.py"],
                }
            ),
            "42",
        ]
        graveyard.write_text("\n".join(lines) + "\n", encoding="utf-8")

        result = compile_graveyard_scars(graveyard)
        assert {r.rule_id for r in result.active_rules} == {
            "SCAR-EVAL-01",
            "SCAR-REGEX-02",
        }
        assert result.malformed_entries_skipped >= 1
        by_id = {r.rule_id: r for r in result.active_rules}
        assert "SCAR-EVAL-01" in by_id
        assert by_id["SCAR-EVAL-01"].source == "graveyard"
        assert by_id["SCAR-EVAL-01"].reason != ""
        assert by_id["SCAR-EVAL-01"].expires_at != ""
        assert "SCAR-REGEX-02" in by_id


class TestAntibodyEvaluationAndZeroFalsePositives:
    """Requirement 2: Compiled antibodies catch AST & regex regressions with zero false positives."""

    def test_ast_and_regex_antibodies_catch_regressions_and_ignore_comments(
        self, tmp_path: Path
    ) -> None:
        rules = [
            AntibodyRuleV1(
                rule_id="AB-EVAL",
                source="astra",
                severity="P0",
                kind="ast",
                pattern="eval(",
                ast_predicate="call:eval",
                reason="Do not call eval()",
                created_at=_iso_utc(-1),
                expires_at=_iso_utc(30),
            ),
            AntibodyRuleV1(
                rule_id="AB-SUBPROC-SHELL",
                source="astra",
                severity="P0",
                kind="ast",
                pattern="subprocess.run(..., shell=True)",
                ast_predicate="call:subprocess.run:shell=True",
                reason="Do not use shell=True",
                created_at=_iso_utc(-1),
                expires_at=_iso_utc(30),
            ),
            AntibodyRuleV1(
                rule_id="AB-BARE-EXCEPT",
                source="graveyard",
                severity="P1",
                kind="ast",
                pattern="except:",
                ast_predicate="bare_except",
                reason="Do not use bare except",
                created_at=_iso_utc(-1),
                expires_at=_iso_utc(30),
            ),
            AntibodyRuleV1(
                rule_id="AB-REGEX-SECRET",
                source="graveyard",
                severity="P1",
                kind="regex",
                pattern=r"FORBIDDEN_BACKDOOR_KEY",
                ast_predicate=None,
                reason="Backdoor key must not be present in code",
                created_at=_iso_utc(-1),
                expires_at=_iso_utc(30),
                exclude_comments=True,
            ),
        ]

        bad_file = tmp_path / "bad_module.py"
        bad_file.write_text(
            "import subprocess\n\n"
            "def run_bad(expr: str) -> object:\n"
            "    token = 'FORBIDDEN_BACKDOOR_KEY'\n"
            "    try:\n"
            "        subprocess.run('echo hi', shell=True, check=False)\n"
            "        return eval(expr)\n"
            "    except:\n"
            "        return token\n",
            encoding="utf-8",
        )

        clean_file = tmp_path / "clean_module.py"
        clean_file.write_text(
            '"""Module docs mentioning eval(x), subprocess.run(..., shell=True),\n'
            'bare except:, and FORBIDDEN_BACKDOOR_KEY as examples only."""\n\n'
            "import subprocess\n\n"
            "# Comment: never use eval() or FORBIDDEN_BACKDOOR_KEY or shell=True\n"
            "def run_safe(args: list[str]) -> int:\n"
            "    try:\n"
            "        proc = subprocess.run(args, shell=False, check=False)\n"
            "        return proc.returncode\n"
            "    except OSError:\n"
            "        return 1\n",
            encoding="utf-8",
        )

        bad_eval = evaluate_antibodies([bad_file], rules, repo_root=tmp_path)
        triggered_ids = {f["rule_id"] for f in bad_eval["findings"]}
        assert triggered_ids == {
            "AB-EVAL",
            "AB-SUBPROC-SHELL",
            "AB-BARE-EXCEPT",
            "AB-REGEX-SECRET",
        }
        assert bad_eval["active_rules_evaluated"] == 4
        assert bad_eval["expired_rules_skipped"] == 0

        clean_eval = evaluate_antibodies([clean_file], rules, repo_root=tmp_path)
        assert clean_eval["findings"] == []
        assert clean_eval["active_rules_evaluated"] == 4


class TestExpiredAntibodySkipping:
    """Requirement 3: Expired antibodies are skipped cleanly at compile time and evaluate time."""

    def test_expired_rules_skipped_at_compile_and_evaluate(self, tmp_path: Path) -> None:
        graveyard = tmp_path / "graveyard.jsonl"
        graveyard.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "rule_id": "SCAR-ACTIVE",
                            "severity": "P0",
                            "ast_predicate": "call:eval",
                            "reason": "Active eval guard",
                            "expires_at": _iso_utc(15),
                        }
                    ),
                    json.dumps(
                        {
                            "rule_id": "SCAR-EXPIRED",
                            "severity": "P0",
                            "ast_predicate": "bare_except",
                            "reason": "Expired bare-except guard",
                            "expires_at": _iso_utc(-5),
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        compiled = compile_antibodies(graveyard_path=graveyard)
        assert len(compiled.active_rules) == 1
        assert compiled.active_rules[0].rule_id == "SCAR-ACTIVE"
        assert compiled.expired_rules_skipped == 1

        # Also verify evaluate_antibodies skips an expired rule passed directly
        expired_rule = AntibodyRuleV1(
            rule_id="DIRECT-EXPIRED",
            source="graveyard",
            severity="P0",
            kind="ast",
            pattern="except:",
            ast_predicate="bare_except",
            reason="Already expired",
            created_at=_iso_utc(-100),
            expires_at=_iso_utc(-10),
        )
        sample = tmp_path / "sample.py"
        sample.write_text("try:\n    x = 1\nexcept:\n    x = 2\n", encoding="utf-8")

        eval_res = evaluate_antibodies([sample], [expired_rule], repo_root=tmp_path)
        assert eval_res["findings"] == []
        assert eval_res["expired_rules_skipped"] == 1
        assert eval_res["active_rules_evaluated"] == 0


class TestCounterfactualProbes:
    """Requirement 4: Counterfactual probes catch Win32 path, NaN/Inf, and mock-tautology hazards."""

    def test_win32_adversarial_path_probe(self, tmp_path: Path) -> None:
        bad = tmp_path / "io_bad.py"
        bad.write_text(
            "import os\nfrom pathlib import Path\n\n"
            "def write_stuff(base: str) -> None:\n"
            "    open('CON', 'w')\n"
            "    Path('NUL.txt').write_text('hi')\n"
            "    os.path.join(base, '../escape')\n",
            encoding="utf-8",
        )
        clean = tmp_path / "io_clean.py"
        clean.write_text(
            "from pathlib import Path\n\n"
            "# Comment mentioning CON and NUL.txt\n"
            "def write_safe(root: Path) -> None:\n"
            "    label = 'CON is a conference name'\n"
            "    (root / 'output.txt').write_text(label, encoding='utf-8')\n",
            encoding="utf-8",
        )

        bad_findings = run_counterfactual_probes([bad], repo_root=tmp_path)
        win32_hits = [f for f in bad_findings if "win32" in str(f.get("probe", f.get("rule_id", ""))).lower()]
        assert len(win32_hits) >= 3

        clean_findings = run_counterfactual_probes([clean], repo_root=tmp_path)
        assert clean_findings == []

    def test_nan_inf_numeric_guard_probe(self, tmp_path: Path) -> None:
        bad = tmp_path / "math_bad.py"
        bad.write_text(
            "def check_val(x: float) -> bool:\n"
            "    return x == float('nan')\n\n"
            "def scale(x: float) -> float:\n"
            "    return x / float('inf') + 1.0\n",
            encoding="utf-8",
        )
        clean = tmp_path / "math_clean.py"
        clean.write_text(
            "import math\n\n"
            "def check_val(x: float) -> bool:\n"
            "    return math.isnan(x)\n\n"
            "def scale(x: float) -> float:\n"
            "    limit = float('inf')\n"
            "    if not math.isfinite(x):\n"
            "        return 0.0\n"
            "    return min(x, limit)\n",
            encoding="utf-8",
        )

        bad_findings = run_counterfactual_probes([bad], repo_root=tmp_path)
        nan_hits = [f for f in bad_findings if "nan" in str(f.get("probe", f.get("rule_id", ""))).lower()]
        assert len(nan_hits) >= 2

        clean_findings = run_counterfactual_probes([clean], repo_root=tmp_path)
        assert clean_findings == []

    def test_null_work_mock_tautology_probe(self, tmp_path: Path) -> None:
        bad_test = tmp_path / "test_bad_suite.py"
        bad_test.write_text(
            "from unittest.mock import MagicMock\n\n"
            "def test_empty() -> None:\n"
            "    pass\n\n"
            "def test_mock_only() -> None:\n"
            "    m = MagicMock()\n"
            "    m.return_value = 42\n"
            "    assert m() == 42\n",
            encoding="utf-8",
        )
        good_test = tmp_path / "test_good_suite.py"
        good_test.write_text(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n\n"
            "def test_add_real() -> None:\n"
            "    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )

        bad_findings = run_counterfactual_probes([bad_test], repo_root=tmp_path)
        mock_hits = [
            f
            for f in bad_findings
            if "null_work" in str(f.get("probe", f.get("rule_id", ""))).lower()
            or "mock" in str(f.get("probe", f.get("rule_id", ""))).lower()
        ]
        assert len(mock_hits) >= 2

        good_findings = run_counterfactual_probes([good_test], repo_root=tmp_path)
        assert good_findings == []


class TestEndToEndCLIAndTelemetry:
    """Requirement 5: End-to-end CLI on real temp git repo, <2s, fail-closed, telemetry ledger."""

    def test_command_spec_and_telemetry_helpers(self, tmp_path: Path, monkeypatch: object) -> None:
        assert COMMAND_SPEC.name == "verify-falsify"
        assert COMMAND_SPEC.handler is cmd_verify_falsify

        contract, effect = build_decision_telemetry(
            passed=True,
            files_scanned=["a.py"],
            active_antibodies=1,
            expired_antibodies_skipped=0,
            findings_count=0,
            probe_findings_count=0,
            elapsed_ms=5.2,
        )
        assert contract["schema_version"] == "DecisionContractV1"
        assert effect["schema_version"] == "DecisionEffectV1"
        assert contract["provenance"] == "live_execution"
        assert effect["provenance"] == "live_execution"

        # Verify AntibodyFinding serialization works cleanly
        finding = AntibodyFinding(
            rule_id="R1",
            source="astra",
            severity="P0",
            kind="ast",
            file_path="a.py",
            line_number=1,
            message="msg",
            reason="reason",
            expires_at=_iso_utc(10),
        )
        assert finding.to_dict()["rule_id"] == "R1"

        ops_dir = tmp_path / ".ops"
        monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))  # type: ignore[attr-defined]
        emitted = emit_verify_falsify_telemetry(
            decision_contract=contract,
            decision_effect=effect,
            repo_root=tmp_path,
        )
        assert isinstance(emitted, bool)

    def test_commands_live_entrypoint_registration_and_dispatch(
        self, tmp_path: Path, capsys: object
    ) -> None:
        discovered = discover_commands()
        assert "verify-falsify" in discovered

        parser = argparse.ArgumentParser(prog="fractalpus")
        subparsers = parser.add_subparsers(dest="command")
        registered = register_all_commands(subparsers)
        assert "verify-falsify" in registered

        sample = tmp_path / "clean_target.py"
        sample.write_text("def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8")

        args = parser.parse_args(
            [
                "verify-falsify",
                "--paths",
                str(sample),
                "--repo-root",
                str(tmp_path),
                "--json",
            ]
        )
        rc = args.func(args)
        assert rc == 0
        captured = capsys.readouterr()  # type: ignore[attr-defined]
        payload = json.loads(captured.out)
        assert payload["status"] == "pass"
        assert payload["passed"] is True
        assert payload["decision_contract"]["schema_version"] == "DecisionContractV1"
        assert payload["decision_effect"]["schema_version"] == "DecisionEffectV1"

    def test_cli_fails_closed_on_seeded_regression_and_emits_telemetry(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo_fail"
        repo.mkdir()
        ops_dir = tmp_path / "ops_ledger"
        ops_dir.mkdir()

        graveyard_entry = json.dumps(
            {
                "rule_id": "SCAR-CLI-EVAL",
                "severity": "P0",
                "ast_predicate": "call:eval",
                "reason": "eval() forbidden by graveyard scar",
                "expires_at": _iso_utc(30),
            }
        )
        _init_git_repo(
            repo,
            {
                ".ops/graveyard.jsonl": graveyard_entry + "\n",
                "app.py": "def greet(name: str) -> str:\n    return f'hello {name}'\n",
            },
        )
        _commit_changes(
            repo,
            {
                "app.py": (
                    "def run_user(expr: str) -> object:\n"
                    "    return eval(expr)\n"
                ),
            },
            message="seed eval regression",
        )

        env = os.environ.copy()
        env["FRACTALPUS_OPS_DIR"] = str(ops_dir)
        env["PYTHONPATH"] = str(REPO_ROOT)

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "fractalpus.cli",
                "verify-falsify",
                "--diff-base",
                "HEAD~1",
                "--compile-graveyard",
                "--json",
                "--repo-root",
                str(repo),
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        assert proc.returncode == 1, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        payload = json.loads(proc.stdout)
        assert payload["status"] == "fail"
        assert payload["passed"] is False
        assert payload["elapsed_ms"] < 2000
        assert payload["active_antibodies"] >= 1
        assert len(payload["findings"]) >= 1
        assert payload["decision_contract"]["schema_version"] == "DecisionContractV1"
        assert payload["decision_effect"]["schema_version"] == "DecisionEffectV1"

        ledger_file = ops_dir / "capability_ledger.jsonl"
        assert ledger_file.exists(), "Expected telemetry in FRACTALPUS_OPS_DIR/capability_ledger.jsonl"
        ledger_lines = [ln for ln in ledger_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(ledger_lines) >= 1

    def test_cli_passes_on_clean_diff(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo_pass"
        repo.mkdir()
        ops_dir = tmp_path / "ops_ledger_pass"
        ops_dir.mkdir()

        graveyard_entry = json.dumps(
            {
                "rule_id": "SCAR-CLI-EVAL",
                "severity": "P0",
                "ast_predicate": "call:eval",
                "reason": "eval() forbidden by graveyard scar",
                "expires_at": _iso_utc(30),
            }
        )
        _init_git_repo(
            repo,
            {
                ".ops/graveyard.jsonl": graveyard_entry + "\n",
                "app.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            },
        )
        _commit_changes(
            repo,
            {
                "app.py": (
                    "def add(a: int, b: int) -> int:\n"
                    "    return a + b\n\n"
                    "def multiply(a: int, b: int) -> int:\n"
                    "    return a * b\n"
                ),
            },
            message="add clean multiply helper",
        )

        env = os.environ.copy()
        env["FRACTALPUS_OPS_DIR"] = str(ops_dir)
        env["PYTHONPATH"] = str(REPO_ROOT)

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "fractalpus.cli",
                "verify-falsify",
                "--diff-base",
                "HEAD~1",
                "--compile-graveyard",
                "--json",
                "--repo-root",
                str(repo),
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        payload = json.loads(proc.stdout)
        assert payload["status"] == "pass"
        assert payload["passed"] is True
        assert payload["elapsed_ms"] < 2000
        assert payload["findings"] == []
        assert payload["decision_contract"]["schema_version"] == "DecisionContractV1"
        assert payload["decision_effect"]["schema_version"] == "DecisionEffectV1"


class TestPass1AstraP1Regressions:
    """Behavioral regression tests for Pass-1 Astra P1 fixes (#1-#9)."""

    def test_p1_1_invalid_diff_base_fails_closed(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo_bad_ref"
        repo.mkdir()
        _init_git_repo(repo, {"app.py": "def ok() -> int:\n    return 1\n"})

        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_ROOT)

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "fractalpus.cli",
                "verify-falsify",
                "--diff-base",
                "nonexistent-ref-xyz",
                "--json",
                "--repo-root",
                str(repo),
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        assert proc.returncode == 1, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        payload = json.loads(proc.stdout)
        assert payload["passed"] is False
        assert payload["status"] == "fail"

    def test_p1_2_missing_findings_json_and_invalid_regex_fail_closed(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo_missing_findings"
        repo.mkdir()
        sample = repo / "app.py"
        sample.write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
        missing_path = tmp_path / "nonexistent" / "findings.json"

        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_ROOT)

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "fractalpus.cli",
                "verify-falsify",
                "--paths",
                str(sample),
                "--findings-json",
                str(missing_path),
                "--json",
                "--repo-root",
                str(repo),
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        assert proc.returncode == 1, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        payload = json.loads(proc.stdout)
        assert payload["passed"] is False

        # Invalid regex in Astra input is rejected and not included in active_rules
        bad_astra = compile_astra_findings(
            [
                {
                    "id": "ASTRA-BAD-REGEX",
                    "severity": "P0",
                    "kind": "regex",
                    "pattern": "[unclosed(regex",
                    "reason": "Broken regex must be skipped",
                }
            ]
        )
        assert bad_astra.malformed_entries_skipped >= 1
        assert all(r.rule_id != "ASTRA-BAD-REGEX" for r in bad_astra.active_rules)

        # Invalid regex in graveyard input is also rejected
        graveyard = tmp_path / "bad_regex_graveyard.jsonl"
        graveyard.write_text(
            json.dumps(
                {
                    "rule_id": "SCAR-BAD-REGEX",
                    "severity": "P0",
                    "kind": "regex",
                    "pattern": "[unclosed(regex",
                    "reason": "Broken graveyard regex",
                    "expires_at": _iso_utc(30),
                }
            )
            + "\n",
            encoding="utf-8",
        )
        bad_graveyard = compile_graveyard_scars(graveyard)
        assert bad_graveyard.malformed_entries_skipped >= 1
        assert all(r.rule_id != "SCAR-BAD-REGEX" for r in bad_graveyard.active_rules)

    def test_p1_3_rule_id_collision_preserves_file_globs(self) -> None:
        findings = [
            {
                "severity": "P0",
                "kind": "regex",
                "pattern": "FORBIDDEN_CROSS_LANG_TOKEN",
                "reason": "Block token in Python",
                "file_globs": ["*.py"],
            },
            {
                "severity": "P0",
                "kind": "regex",
                "pattern": "FORBIDDEN_CROSS_LANG_TOKEN",
                "reason": "Block token in TypeScript",
                "file_globs": ["*.ts"],
            },
        ]
        compiled = compile_astra_findings(findings)
        assert compiled.active_rules
        all_globs = {glob for rule in compiled.active_rules for glob in rule.file_globs}
        assert "*.py" in all_globs
        assert "*.ts" in all_globs

    def test_p1_4_native_graveyard_expires_utc_and_valid_to(self, tmp_path: Path) -> None:
        graveyard = tmp_path / "native_expired_graveyard.jsonl"
        graveyard.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "rule_id": "SCAR-EXPIRES-UTC",
                            "severity": "P0",
                            "ast_predicate": "call:eval",
                            "reason": "Expired via expires_utc",
                            "expires_utc": "2021-01-01T00:00:00Z",
                        }
                    ),
                    json.dumps(
                        {
                            "rule_id": "SCAR-VALID-TO",
                            "severity": "P0",
                            "ast_predicate": "bare_except",
                            "reason": "Expired via valid_to",
                            "valid_to": "2021-01-01T00:00:00Z",
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        compiled = compile_graveyard_scars(graveyard)
        assert compiled.expired_rules_skipped >= 2
        active_ids = {r.rule_id for r in compiled.active_rules}
        assert "SCAR-EXPIRES-UTC" not in active_ids
        assert "SCAR-VALID-TO" not in active_ids

    def test_p1_5_from_import_alias_resolution(self, tmp_path: Path) -> None:
        rule = AntibodyRuleV1(
            rule_id="AB-PICKLE-LOADS",
            source="astra",
            severity="P0",
            kind="ast",
            pattern="pickle.loads(",
            ast_predicate="call:pickle.loads",
            reason="Unsafe pickle deserialization",
            created_at=_iso_utc(-1),
            expires_at=_iso_utc(30),
        )
        target = tmp_path / "deser.py"
        target.write_text(
            "from pickle import loads\n"
            "from pickle import loads as p_loads\n\n"
            "def parse_direct(data: bytes) -> object:\n"
            "    return loads(data)\n\n"
            "def parse_aliased(data: bytes) -> object:\n"
            "    return p_loads(data)\n",
            encoding="utf-8",
        )

        result = evaluate_antibodies([target], [rule], repo_root=tmp_path)
        hit_lines = {
            f["line_number"]
            for f in result["findings"]
            if f["rule_id"] == "AB-PICKLE-LOADS"
        }
        assert 5 in hit_lines
        assert 8 in hit_lines

    def test_p1_6_win32_probe_write_text_and_path_div_nul(self, tmp_path: Path) -> None:
        safe_file = tmp_path / "safe_write.py"
        safe_file.write_text(
            "from pathlib import Path\n\n"
            "def emit_doc(p: Path) -> None:\n"
            '    p.write_text("open(\'CON\') or NUL.txt", encoding="utf-8")\n',
            encoding="utf-8",
        )
        unsafe_file = tmp_path / "unsafe_path_div.py"
        unsafe_file.write_text(
            "from pathlib import Path\n\n"
            "def bad_target() -> Path:\n"
            '    return Path("out") / "NUL.txt"\n',
            encoding="utf-8",
        )

        safe_findings = run_counterfactual_probes([safe_file], repo_root=tmp_path)
        safe_win32 = [
            f
            for f in safe_findings
            if "win32" in str(f.get("probe", f.get("rule_id", ""))).lower()
        ]
        assert safe_win32 == []

        unsafe_findings = run_counterfactual_probes([unsafe_file], repo_root=tmp_path)
        unsafe_win32 = [
            f
            for f in unsafe_findings
            if "win32" in str(f.get("probe", f.get("rule_id", ""))).lower()
        ]
        assert unsafe_win32

    def test_p1_7_unrelated_isnan_does_not_suppress_unguarded_inf(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "unguarded_inf.py"
        target.write_text(
            "import math\n\n"
            "def compute(x: float, y: float) -> float:\n"
            "    if math.isnan(y):\n"
            "        return 0.0\n"
            '    return x * float("inf")\n',
            encoding="utf-8",
        )

        findings = run_counterfactual_probes([target], repo_root=tmp_path)
        nan_hits = [
            f
            for f in findings
            if "nan" in str(f.get("probe", f.get("rule_id", ""))).lower()
        ]
        assert nan_hits

    def test_p1_8_parametrized_mock_tautology_is_caught(self, tmp_path: Path) -> None:
        target = tmp_path / "test_param_tautology.py"
        target.write_text(
            "import pytest\n"
            "from unittest.mock import MagicMock\n\n"
            '@pytest.mark.parametrize("x", [1])\n'
            "def test_mock_param(x: int) -> None:\n"
            "    m = MagicMock()\n"
            "    m.return_value = x\n"
            "    assert m() == x\n",
            encoding="utf-8",
        )

        findings = run_counterfactual_probes([target], repo_root=tmp_path)
        mock_hits = [
            f
            for f in findings
            if "null_work" in str(f.get("probe", f.get("rule_id", ""))).lower()
            or "mock" in str(f.get("probe", f.get("rule_id", ""))).lower()
        ]
        assert mock_hits

    def test_p1_9_telemetry_4_gate_effective_fields(self) -> None:
        contract, effect = build_decision_telemetry(
            passed=True,
            files_scanned=["app.py"],
            active_antibodies=2,
            expired_antibodies_skipped=0,
            findings_count=0,
            probe_findings_count=0,
            elapsed_ms=12.5,
        )
        assert contract["schema_version"] == "DecisionContractV1"
        assert effect["schema_version"] == "DecisionEffectV1"
        assert any(
            isinstance(contract.get(key), str) and contract[key].strip()
            for key in ("identified_consumer", "consumer_id")
        )
        delta = effect.get("behavioral_delta")
        assert isinstance(delta, dict)
        assert "changed" in delta
        assert "before" in delta
        assert "after" in delta

