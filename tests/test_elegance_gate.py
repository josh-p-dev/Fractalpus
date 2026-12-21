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
    """audit_changed_elegance returns ok=True when non-strict and ok=False when strict on P1."""
    bad = _write_py(tmp_path / "bad.py", "def broken(:\n    pass\n")

    non_strict = audit_changed_elegance(tmp_path, files=[bad], strict=False)
    assert non_strict["p1_count"] == 1
    assert non_strict["ok"] is True

    strict = audit_changed_elegance(tmp_path, files=[bad], strict=True)
    assert strict["p1_count"] == 1
    assert strict["ok"] is False


def test_cli_main_json_strict_and_files(tmp_path: Path, capsys) -> None:
    """CLI main supports --json, --strict, and --files with proper exit codes."""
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
    assert exit_non_strict == 0
    payload_non_strict = json.loads(capsys.readouterr().out)
    assert payload_non_strict["ok"] is True
    assert payload_non_strict["p1_count"] == 1

    exit_strict = main(["--repo", str(tmp_path), "--json", "--strict", "--files", str(bad)])
    assert exit_strict == 1
    payload_strict = json.loads(capsys.readouterr().out)
    assert payload_strict["ok"] is False
    assert payload_strict["p1_count"] == 1
