"""Tests for fact_card.format_summary() and CLI main()."""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import sys

BENCHMARKS_DIR = Path(__file__).resolve().parents[1] / "benchmarks"
if str(BENCHMARKS_DIR) not in sys.path:
    sys.path.insert(0, str(BENCHMARKS_DIR))

from fact_card import extract_fact_card, format_summary, main  # noqa: E402


def test_format_summary_multi_symbol(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text(
        '"""Sample module docstring."""\n'
        "import os\n"
        "from pathlib import Path\n\n"
        "MAX_RETRIES = 3\n"
        "DEFAULT_CONFIG = {'a': 1}\n\n"
        "def compute_score(x: int) -> int:\n"
        "    return x * 2\n\n"
        "def helper() -> None:\n"
        "    pass\n",
        encoding="utf-8",
    )

    card = extract_fact_card(tmp_path, "sample.py")
    summary = format_summary(card)
    full_json = json.dumps(asdict(card), indent=2)

    assert "sample.py |" in summary
    assert "symbols=4" in summary
    assert "imports=2" in summary
    assert "mode=full" in summary
    assert "sparse=False" in summary
    assert "roles=config:1,internal:1,limit:1,model:1" in summary
    assert f"sha={card.ast_sha256[:12]}" in summary
    assert len(summary.splitlines()) == 1
    assert len(summary) < len(full_json) // 4


def test_format_summary_empty_module(tmp_path: Path) -> None:
    target = tmp_path / "empty.py"
    target.write_text('"""Empty module."""\n', encoding="utf-8")

    card = extract_fact_card(tmp_path, "empty.py")
    summary = format_summary(card)

    assert "empty.py |" in summary
    assert "symbols=0" in summary
    assert "imports=0" in summary
    assert "mode=docstring_only" in summary
    assert "sparse=True" in summary
    assert "roles=none" in summary
    assert f"sha={card.ast_sha256[:12]}" in summary


def test_main_full_json(tmp_path: Path, capsys) -> None:
    target = tmp_path / "mod.py"
    target.write_text(
        "import sys\n\n"
        "def alpha() -> int:\n"
        "    return 1\n",
        encoding="utf-8",
    )

    rc = main(["--repo-root", str(tmp_path), "mod.py"])
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.err == ""
    data = json.loads(captured.out)
    assert data["rel_path"] == "mod.py"
    assert "defined_symbols" in data
    assert "imported_symbols" in data
    assert data["imported_symbols"] == ["sys"]
    assert len(data["defined_symbols"]) == 1


def test_main_summary_flag(tmp_path: Path, capsys) -> None:
    target = tmp_path / "mod.py"
    target.write_text(
        "import json\n\n"
        "def beta() -> None:\n"
        "    pass\n",
        encoding="utf-8",
    )

    rc = main(["--repo-root", str(tmp_path), "--summary", "mod.py"])
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.err == ""
    out = captured.out.strip()
    assert out.startswith("mod.py |")
    assert "symbols=1" in out
    assert "imports=1" in out
    assert "roles=internal:1" in out


def test_main_missing_file_returns_nonzero(tmp_path: Path, capsys) -> None:
    rc = main(["--repo-root", str(tmp_path), "does_not_exist.py"])
    captured = capsys.readouterr()

    assert rc == 1
    assert captured.out == ""
    assert captured.err.strip() != ""
