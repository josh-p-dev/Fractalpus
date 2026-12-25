"""Unit tests for fractalpus.elegance_gate."""
from __future__ import annotations

import json
from pathlib import Path

from fractalpus.elegance_gate import (
    analyze_file_elegance,
    audit_changed_elegance,
    main,
)


def _write_py(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


def test_clean_file(tmp_path: Path) -> None:
    """Clean, documented file scores 100 with zero findings."""
    target = _write_py(
        tmp_path / "clean.py",
        '''"""Clean sample module."""


class Greeter:
    """Greets a user by name."""

    def greet(self, name: str) -> str:
        """Return a greeting message."""
        return f"Hello, {name}!"
''',
    )

    report = analyze_file_elegance(target)

    assert report["elegance_score"] == 100
    assert report["p1_count"] == 0
    assert report["p2_count"] == 0
    assert report["findings"] == []


def test_missing_file(tmp_path: Path) -> None:
    """Missing file reports a single P1 missing_file finding."""
    report = analyze_file_elegance(tmp_path / "does_not_exist.py")

    assert report["p1_count"] == 1
    assert report["p2_count"] == 0
    assert report["findings"][0]["rule"] == "missing_file"
    assert report["findings"][0]["severity"] == "p1"


def test_syntax_error(tmp_path: Path) -> None:
    """File with invalid Python syntax reports a single P1 syntax_error finding."""
    target = _write_py(tmp_path / "broken.py", "def oops(:\n    pass\n")

    report = analyze_file_elegance(target)

    assert report["p1_count"] == 1
    assert report["p2_count"] == 0
    assert report["findings"][0]["rule"] == "syntax_error"
    assert report["findings"][0]["severity"] == "p1"


def test_long_function_p2_and_p1(tmp_path: Path) -> None:
    """function_too_long escalates from p2 (> limit) to p1 (> 1.5 * limit)."""
    p2_body = "\n".join(f"    x{i} = {i}" for i in range(12))
    p2_file = _write_py(
        tmp_path / "long_p2.py",
        f'def medium() -> None:\n    """Long enough for p2."""\n{p2_body}\n',
    )
    p2_report = analyze_file_elegance(p2_file, max_func_lines=10)
    p2_hits = [f for f in p2_report["findings"] if f["rule"] == "function_too_long"]
    assert len(p2_hits) == 1
    assert p2_hits[0]["severity"] == "p2"

    p1_body = "\n".join(f"    x{i} = {i}" for i in range(20))
    p1_file = _write_py(
        tmp_path / "long_p1.py",
        f'def huge() -> None:\n    """Long enough for p1."""\n{p1_body}\n',
    )
    p1_report = analyze_file_elegance(p1_file, max_func_lines=10)
    p1_hits = [f for f in p1_report["findings"] if f["rule"] == "function_too_long"]
    assert len(p1_hits) == 1
    assert p1_hits[0]["severity"] == "p1"


def test_deep_nesting(tmp_path: Path) -> None:
    """Deeply nested control flow reports excessive_nesting."""
    target = _write_py(
        tmp_path / "nested.py",
        '''def deeply_nested(a: bool, b: bool, c: bool) -> int:
    """Trigger excessive nesting with low threshold."""
    if a:
        if b:
            if c:
                return 1
    return 0
''',
    )

    report = analyze_file_elegance(target, max_nesting=2)
    hits = [f for f in report["findings"] if f["rule"] == "excessive_nesting"]

    assert len(hits) == 1
    assert hits[0]["symbol"] == "deeply_nested"
    assert hits[0]["severity"] == "p2"


def test_duplicate_block(tmp_path: Path) -> None:
    """Repeated normalized line windows report duplicate_block."""
    block = "\n".join(
        [
            "    total += 1",
            "    total += 2",
            "    total += 3",
            "    total += 4",
            "    total += 5",
        ]
    )
    target = _write_py(
        tmp_path / "dup.py",
        f'''def first(total: int) -> int:
    """First copy."""
{block}
    return total


def second(total: int) -> int:
    """Second copy."""
{block}
    return total
''',
    )

    report = analyze_file_elegance(target, min_dup_lines=5)
    hits = [f for f in report["findings"] if f["rule"] == "duplicate_block"]

    assert len(hits) >= 1
    assert all(f["severity"] == "p2" for f in hits)


def test_missing_docstring(tmp_path: Path) -> None:
    """Public class and function without docstrings report missing_docstring."""
    target = _write_py(
        tmp_path / "nodoc.py",
        '''class PublicClass:
    pass


def public_func() -> int:
    return 1


def _private_func() -> int:
    return 2
''',
    )

    report = analyze_file_elegance(target)
    hits = [f for f in report["findings"] if f["rule"] == "missing_docstring"]
    symbols = {f["symbol"] for f in hits}

    assert symbols == {"PublicClass", "public_func"}
    assert all(f["severity"] == "p2" for f in hits)


def test_audit_changed_elegance_strict_vs_non_strict(tmp_path: Path) -> None:
    """audit_changed_elegance fails closed on SyntaxError even when strict=False."""
    bad = _write_py(tmp_path / "bad.py", "def broken(:\n    pass\n")

    non_strict = audit_changed_elegance(tmp_path, files=[bad], strict=False)
    assert non_strict["p1_count"] == 1
    assert non_strict["ok"] is False

    strict = audit_changed_elegance(tmp_path, files=[bad], strict=True)
    assert strict["p1_count"] == 1
    assert strict["ok"] is False


def test_cli_main_json_strict_and_files(tmp_path: Path, capsys) -> None:
    """CLI main supports --json, --strict, and --files; SyntaxError exits 1 even without --strict."""
    clean = _write_py(
        tmp_path / "ok.py",
        'def ok() -> int:\n    """Return one."""\n    return 1\n',
    )
    bad = _write_py(tmp_path / "bad.py", "def broken(:\n    pass\n")

    exit_clean = main(["--repo", str(tmp_path), "--json", "--strict", "--files", str(clean)])
    assert exit_clean == 0
    payload_clean = json.loads(capsys.readouterr().out)
    assert payload_clean["ok"] is True
    assert payload_clean["p1_count"] == 0

    exit_non_strict = main(["--repo", str(tmp_path), "--json", "--files", str(bad)])
    assert exit_non_strict == 1
    payload_non_strict = json.loads(capsys.readouterr().out)
    assert payload_non_strict["ok"] is False
    assert payload_non_strict["p1_count"] == 1

    exit_strict = main(["--repo", str(tmp_path), "--json", "--strict", "--files", str(bad)])
    assert exit_strict == 1
    payload_strict = json.loads(capsys.readouterr().out)
    assert payload_strict["ok"] is False
    assert payload_strict["p1_count"] == 1


def test_audit_changed_elegance_git_error_fails_closed(tmp_path: Path, monkeypatch) -> None:
    """Non-zero git returncode and OSError fail closed with git_error P1 finding."""
    import subprocess
    from unittest.mock import MagicMock

    bad_proc = MagicMock(returncode=128, stdout="", stderr="fatal: not a git repository")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: bad_proc)
    res_rc = audit_changed_elegance(tmp_path, files=None, strict=False)
    assert res_rc["ok"] is False
    assert res_rc["elegance_score"] == 0
    assert res_rc["p1_count"] >= 1
    rules_rc = [f["rule"] for r in res_rc["files"] for f in r["findings"]]
    assert "git_error" in rules_rc

    def _raise_oserror(*args, **kwargs):
        raise OSError("git executable not found")

    monkeypatch.setattr(subprocess, "run", _raise_oserror)
    res_os = audit_changed_elegance(tmp_path, files=None, strict=False)
    assert res_os["ok"] is False
    assert res_os["elegance_score"] == 0
    assert res_os["p1_count"] >= 1
    rules_os = [f["rule"] for r in res_os["files"] for f in r["findings"]]
    assert "git_error" in rules_os


def test_audit_explicit_missing_and_non_utf8_files_fail_closed(tmp_path: Path, capsys) -> None:
    """DEF-RG-06: missing explicit --files and non-UTF-8 files fail closed even when strict=False."""
    missing = tmp_path / "nope.py"
    non_strict_missing = audit_changed_elegance(tmp_path, files=[missing], strict=False)
    assert non_strict_missing["ok"] is False
    assert non_strict_missing["p1_count"] == 1
    assert non_strict_missing["files"][0]["findings"][0]["rule"] == "missing_file"

    exit_missing = main(["--repo", str(tmp_path), "--json", "--files", str(missing)])
    assert exit_missing == 1
    payload_missing = json.loads(capsys.readouterr().out)
    assert payload_missing["ok"] is False
    assert payload_missing["p1_count"] == 1

    bad_utf8 = tmp_path / "bad_utf8.py"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x00")
    non_strict_utf8 = audit_changed_elegance(tmp_path, files=[bad_utf8], strict=False)
    assert non_strict_utf8["ok"] is False
    assert non_strict_utf8["p1_count"] == 1
    assert non_strict_utf8["files"][0]["findings"][0]["rule"] == "read_error"

    exit_utf8 = main(["--repo", str(tmp_path), "--json", "--files", str(bad_utf8)])
    assert exit_utf8 == 1
    payload_utf8 = json.loads(capsys.readouterr().out)
    assert payload_utf8["ok"] is False
    assert payload_utf8["p1_count"] == 1
