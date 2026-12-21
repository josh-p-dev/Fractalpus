"""Unit tests for fractalpus.elegance_gate (Wave 29-C)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.elegance_gate import analyze_file_elegance, audit_changed_elegance
from fractalpus.public_api import (
    PUBLIC_API_SYMBOLS,
    analyze_file_elegance as pub_analyze_file_elegance,
    audit_changed_elegance as pub_audit_changed_elegance,
)


def test_clean_file_scores_100(tmp_path: Path) -> None:
    target = tmp_path / "clean.py"
    target.write_text(
        '"""Clean module."""\n\n\n'
        "def add(a: int, b: int) -> int:\n"
        '    """Add two integers."""\n'
        "    return a + b\n",
        encoding="utf-8",
    )

    result = analyze_file_elegance(target)
    assert result["elegance_score"] == 100
    assert result["findings"] == []


def test_function_too_long(tmp_path: Path) -> None:
    body = "\n".join(f"    x += {i}" for i in range(95))
    target = tmp_path / "long_func.py"
    target.write_text(
        "def very_long_func() -> int:\n"
        '    """Do too many steps."""\n'
        "    x = 0\n"
        f"{body}\n"
        "    return x\n",
        encoding="utf-8",
    )

    result = analyze_file_elegance(target, max_func_lines=60)
    rules = [f["rule"] for f in result["findings"]]
    assert "function_too_long" in rules


def test_excessive_nesting(tmp_path: Path) -> None:
    target = tmp_path / "nested.py"
    target.write_text(
        "def deeply_nested(a, b, c, d, e):\n"
        '    """Deeply nested control flow."""\n'
        "    if a:\n"
        "        for i in b:\n"
        "            if c:\n"
        "                while d:\n"
        "                    if e:\n"
        "                        return i\n"
        "    return None\n",
        encoding="utf-8",
    )

    result = analyze_file_elegance(target, max_nesting=4)
    rules = [f["rule"] for f in result["findings"]]
    assert "excessive_nesting" in rules


def test_too_many_parameters(tmp_path: Path) -> None:
    target = tmp_path / "many_params.py"
    target.write_text(
        "def bloat(a, b, c, d, e, f, g):\n"
        '    """Too many arguments."""\n'
        "    return a + b + c + d + e + f + g\n",
        encoding="utf-8",
    )

    result = analyze_file_elegance(target)
    rules = [f["rule"] for f in result["findings"]]
    assert "too_many_parameters" in rules


def test_missing_docstring_public_only(tmp_path: Path) -> None:
    target = tmp_path / "docstrings.py"
    target.write_text(
        "def public_fn():\n"
        "    return 1\n\n\n"
        "class PublicClass:\n"
        "    pass\n\n\n"
        "def _private_helper():\n"
        "    return 2\n",
        encoding="utf-8",
    )

    result = analyze_file_elegance(target)
    doc_findings = [f for f in result["findings"] if f["rule"] == "missing_docstring"]
    symbols = {f["symbol"] for f in doc_findings}
    assert "public_fn" in symbols
    assert "PublicClass" in symbols
    assert "_private_helper" not in symbols


def test_duplicate_block(tmp_path: Path) -> None:
    block = "\n".join(
        [
            "    alpha = value + 1",
            "    beta = alpha * 2",
            "    gamma = beta - 3",
            "    delta = gamma + 4",
            "    epsilon = delta * 5",
        ]
    )
    target = tmp_path / "dup.py"
    target.write_text(
        "def first(value):\n"
        '    """First function."""\n'
        f"{block}\n"
        "    return epsilon\n\n\n"
        "def second(value):\n"
        '    """Second function."""\n'
        f"{block}\n"
        "    return epsilon\n",
        encoding="utf-8",
    )

    result = analyze_file_elegance(target, min_dup_lines=5)
    rules = [f["rule"] for f in result["findings"]]
    assert "duplicate_block" in rules


def test_audit_changed_elegance_strict_vs_non_strict(tmp_path: Path) -> None:
    target = tmp_path / "bad.py"
    body = "\n".join(f"    x += {i}" for i in range(95))
    target.write_text(
        "def huge(a, b, c, d, e, f, g):\n"
        "    x = 0\n"
        f"{body}\n"
        "    if a:\n"
        "        for _ in range(2):\n"
        "            if b:\n"
        "                if c:\n"
        "                    if d:\n"
        "                        x += 1\n"
        "    return x\n",
        encoding="utf-8",
    )

    non_strict = audit_changed_elegance(tmp_path, files=["bad.py"], strict=False)
    assert "elegance_score" in non_strict
    assert "p1_count" in non_strict
    assert "p2_count" in non_strict
    assert non_strict["p1_count"] > 0
    assert non_strict["ok"] is True

    strict = audit_changed_elegance(tmp_path, files=["bad.py"], strict=True)
    assert strict["p1_count"] > 0
    assert strict["ok"] is False


def test_syntax_error_returns_structured_finding(tmp_path: Path) -> None:
    target = tmp_path / "broken.py"
    target.write_text("def broken(:\n    pass\n", encoding="utf-8")

    result = analyze_file_elegance(target)
    assert len(result["findings"]) >= 1
    finding = result["findings"][0]
    for key in ("severity", "rule", "symbol", "line", "message", "suggestion"):
        assert key in finding


def test_cli_json_output(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text(
        '"""Sample module."""\n\n\n'
        "def greet(name: str) -> str:\n"
        '    """Return greeting."""\n'
        '    return f"hi {name}"\n',
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.elegance_gate",
            "--repo",
            str(tmp_path),
            "--json",
            "--files",
            "sample.py",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert "elegance_score" in payload
    assert "p1_count" in payload
    assert "p2_count" in payload
    assert "ok" in payload


def test_public_api_exports() -> None:
    assert "analyze_file_elegance" in PUBLIC_API_SYMBOLS
    assert "audit_changed_elegance" in PUBLIC_API_SYMBOLS
    assert pub_analyze_file_elegance is analyze_file_elegance
    assert pub_audit_changed_elegance is audit_changed_elegance
