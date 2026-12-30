"""Behavioral tests for the anti-cement, anti-mock-tautology, and invented-cap PR gate."""

from __future__ import annotations

import argparse
import json
import textwrap
from pathlib import Path

from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.commands.anti_mock_gate_cmd import (
    COMMAND_SPEC,
    cmd_anti_mock_gate,
    register_parser,
)
from fractalpus.quality.anti_mock_tautology_gate import (
    Finding,
    GateReport,
    run_anti_mock_gate,
    scan_files,
    scan_source,
)


def _write_py(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content).lstrip(), encoding="utf-8")
    return path


def _categories(findings: list[Finding]) -> set[str]:
    return {f.category for f in findings}


# 1. TDD_THEATER detection with exact file and line numbers
def test_detects_tdd_theater_patterns_with_exact_locations(tmp_path: Path) -> None:
    target = _write_py(
        tmp_path / "tests" / "test_theater_fixture.py",
        '''
        from unittest.mock import patch

        def test_patch_ctx_return_value():
            with patch("pkg.mod.fn", return_value=42):
                assert pkg.mod.fn() == 42

        def test_patch_as_alias_return_value():
            with patch("pkg.mod.fn") as m:
                m.return_value = "ok"
                res = pkg.mod.fn()
                assert res == "ok"

        @patch("pkg.mod.fn", return_value={"ok": True})
        def test_patch_decorator(mock_fn):
            assert mock_fn() == {"ok": True}

        def test_monkeypatch_lambda(monkeypatch):
            monkeypatch.setattr(mod, "fn", lambda *a, **kw: "fake")
            assert mod.fn() == "fake"

        def test_trivial_self_call():
            with patch("pkg.mod.fn") as m:
                m()
                m.assert_called_once()
        ''',
    )

    report = scan_files([target], repo_root=tmp_path)
    theater = [f for f in report.findings if f.category == "TDD_THEATER"]

    assert report.ok is False
    assert len(theater) >= 5
    assert all(f.file.endswith("test_theater_fixture.py") for f in theater)
    assert all(isinstance(f.line, int) and f.line > 0 for f in theater)

    lines = {f.line for f in theater}
    # Assert lines match the actual violating assertions/calls in the fixture
    src_lines = target.read_text(encoding="utf-8").splitlines()
    for line_no in lines:
        assert 1 <= line_no <= len(src_lines)
        assert src_lines[line_no - 1].strip() != ""

    # Confirm each distinct pattern produced a finding on its corresponding region
    expected_regions = [
        (3, 5),    # test_patch_ctx_return_value
        (7, 11),   # test_patch_as_alias_return_value
        (13, 15),  # test_patch_decorator
        (17, 19),  # test_monkeypatch_lambda
        (21, 24),  # test_trivial_self_call
    ]
    for start, end in expected_regions:
        assert any(start <= line_no <= end for line_no in lines), (
            f"Expected TDD_THEATER finding in lines {start}-{end}, got {sorted(lines)}"
        )


# 2. Negative test: clean behavioral test stubbing external dependency
def test_clean_behavioral_test_has_zero_tdd_theater_findings(tmp_path: Path) -> None:
    target = _write_py(
        tmp_path / "tests" / "test_clean_fixture.py",
        '''
        import subprocess
        from types import SimpleNamespace
        from unittest.mock import patch

        def parse_git_branch(repo: str) -> str:
            proc = subprocess.run(
                ["git", "branch", "--show-current"],
                cwd=repo,
                capture_output=True,
                text=True,
                check=True,
            )
            return proc.stdout.strip().upper()

        def test_parse_git_branch_transforms_output():
            fake = SimpleNamespace(stdout="feat/example\\n")
            with patch("subprocess.run", return_value=fake):
                result = parse_git_branch("/repo")
            assert result == "FEAT/EXAMPLE"
        ''',
    )

    findings = scan_source(target.read_text(encoding="utf-8"), target, is_test_file=True)
    theater = [f for f in findings if f.category == "TDD_THEATER"]
    assert theater == []


# 3. CEMENT_PIN detection with exact line numbers
def test_detects_cement_pin_patterns_with_exact_lines(tmp_path: Path) -> None:
    target = _write_py(
        tmp_path / "tests" / "test_cement_fixture.py",
        '''
        def test_inventory_pins(mod, skills, d):
            assert len(skills) == 42
            assert len(mod.__all__) == 5
            assert len(d.keys()) == 3
            assert mod.__all__ == ["alpha", "beta"]

        def test_static_version_and_ci_pins(py_ver, workflow):
            assert py_ver == "3.10"
            assert workflow == "ci.yml"
        ''',
    )

    report = scan_files([target], repo_root=tmp_path)
    pins = [f for f in report.findings if f.category == "CEMENT_PIN"]
    pin_lines = {f.line for f in pins}

    assert report.ok is False
    expected_lines = {2, 3, 4, 5, 8, 9}
    assert expected_lines.issubset(pin_lines), (
        f"Expected CEMENT_PIN findings on lines {sorted(expected_lines)}, got {sorted(pin_lines)}"
    )


# 4. INVENTED_CAP detection
def test_detects_invented_cap_patterns(tmp_path: Path) -> None:
    target = _write_py(
        tmp_path / "fractalpus" / "caps_fixture.py",
        '''
        HARD_CAP_WORKERS = 8
        MAX_WORKERS = 4
        MAX_SEATS = 10
        MAX_TABS = 16

        def clamp_worker_concurrency(requested: int) -> int:
            return min(requested, HARD_CAP_WORKERS)
        ''',
    )

    report = scan_files([target], repo_root=tmp_path)
    caps = [f for f in report.findings if f.category == "INVENTED_CAP"]
    cap_symbols = {f.symbol for f in caps}
    cap_lines = {f.line for f in caps}

    assert report.ok is False
    assert {1, 2, 3, 4}.issubset(cap_lines)
    assert any("clamp_worker_concurrency" in sym or "HARD_CAP_WORKERS" in sym for sym in cap_symbols)
    assert len(caps) >= 5


# 5. Arbitrary diff size test (60 files, no truncation or cap)
def test_scans_all_sixty_files_without_cap_or_truncation(tmp_path: Path) -> None:
    generated: list[Path] = []
    for idx in range(1, 61):
        if idx == 1:
            body = '''
                def test_first():
                    assert len(skills) == 99
            '''
        elif idx == 60:
            body = '''
                def test_last():
                    assert len(commands) == 12
            '''
        else:
            body = f'''
                def test_clean_{idx}():
                    value = {idx} + 1
                    assert value > 0
            '''
        generated.append(_write_py(tmp_path / "tests" / f"test_batch_{idx:02d}.py", body))

    report = run_anti_mock_gate(repo_root=tmp_path, files=generated)
    assert isinstance(report, GateReport)
    assert report.files_scanned == 60
    assert report.ok is False
    assert any(f.file.endswith("test_batch_01.py") for f in report.findings)
    assert any(f.file.endswith("test_batch_60.py") for f in report.findings)


# 6. Live CLI entrypoint test (violating exit 1 + JSON, clean exit 0)
def test_cli_anti_mock_gate_exit_codes_and_json_output(tmp_path: Path, capsys) -> None:
    bad_file = _write_py(
        tmp_path / "tests" / "test_bad_cli.py",
        '''
        def test_pin(skills):
            assert len(skills) == 7
        ''',
    )
    clean_file = _write_py(
        tmp_path / "tests" / "test_clean_cli.py",
        '''
        def test_sum():
            assert sum([1, 2, 3]) == 6
        ''',
    )

    assert COMMAND_SPEC.name == "anti-mock-gate"
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    bad_args = parser.parse_args(
        ["anti-mock-gate", "--repo-root", str(tmp_path), "--files", str(bad_file), "--json"]
    )
    bad_code = cmd_anti_mock_gate(bad_args)
    bad_out = capsys.readouterr().out
    bad_payload = json.loads(bad_out)

    assert bad_code == 1
    assert bad_payload["ok"] is False
    assert bad_payload["files_scanned"] == 1
    assert len(bad_payload["findings"]) >= 1

    clean_args = parser.parse_args(
        ["anti-mock-gate", "--repo-root", str(tmp_path), "--files", str(clean_file), "--json"]
    )
    clean_code = cmd_anti_mock_gate(clean_args)
    clean_out = capsys.readouterr().out
    clean_payload = json.loads(clean_out)

    assert clean_code == 0
    assert clean_payload["ok"] is True
    assert clean_payload["findings"] == []


# 6b. Live fractalpus.commands registry discovery & dispatch test
def test_live_commands_registry_discovers_and_executes_anti_mock_gate(
    tmp_path: Path, capsys
) -> None:
    bad_file = _write_py(
        tmp_path / "tests" / "test_bad_registry.py",
        '''
        def test_pin(skills):
            assert len(skills) == 7
        ''',
    )
    clean_file = _write_py(
        tmp_path / "tests" / "test_clean_registry.py",
        '''
        def test_add():
            assert 2 + 2 == 4
        ''',
    )

    discover_commands(reload=True)
    spec = get_command_spec("anti-mock-gate")
    assert spec is not None
    assert spec.name == "anti-mock-gate"

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    bad_args = parser.parse_args(
        ["anti-mock-gate", "--repo-root", str(tmp_path), "--files", str(bad_file), "--json"]
    )
    bad_code = spec.handler(bad_args)
    bad_payload = json.loads(capsys.readouterr().out)

    assert bad_code == 1
    assert bad_payload["ok"] is False
    assert bad_payload["files_scanned"] == 1
    assert any(f["category"] == "CEMENT_PIN" for f in bad_payload["findings"])

    clean_args = parser.parse_args(
        ["anti-mock-gate", "--repo-root", str(tmp_path), "--files", str(clean_file), "--json"]
    )
    clean_code = spec.handler(clean_args)
    clean_payload = json.loads(capsys.readouterr().out)

    assert clean_code == 0
    assert clean_payload["ok"] is True
    assert clean_payload["findings"] == []


# 7. Self-dogfood test
def test_self_dogfood_gate_passes_cleanly() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    targets = [
        repo_root / "fractalpus" / "quality" / "anti_mock_tautology_gate.py",
        repo_root / "fractalpus" / "commands" / "anti_mock_gate_cmd.py",
        Path(__file__).resolve(),
    ]

    report = scan_files(targets, repo_root=repo_root)
    assert report.ok is True, f"Self-dogfood violations: {report.to_json(indent=2)}"
    assert report.findings == []
    assert report.files_scanned == len(targets)
