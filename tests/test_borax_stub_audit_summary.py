"""Targeted unit tests for `--summary` flag on scripts/borax_stub_audit.py."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import borax_stub_audit as audit  # noqa: E402


def _make_clean_repo(root: Path) -> Path:
    pkg = root / "fractalpus"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "core.py").write_text(
        "def run() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    (pkg / "cli.py").write_text(
        "from fractalpus import core\n\n"
        "def main() -> int:\n    return core.run()\n",
        encoding="utf-8",
    )
    return root


def _make_violating_repo(root: Path) -> Path:
    pkg = root / "fractalpus"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "core.py").write_text(
        "def run() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    (pkg / "orphan.py").write_text(
        "def unused() -> int:\n    return 42\n",
        encoding="utf-8",
    )
    (pkg / "api.py").write_text(
        "def handle_request() -> None:\n"
        '    raise NotImplementedError("pending")\n',
        encoding="utf-8",
    )
    (pkg / "cli.py").write_text(
        "from fractalpus import api, core\n\n"
        "def main() -> int:\n"
        "    api.handle_request()\n"
        "    return core.run()\n",
        encoding="utf-8",
    )
    return root


def test_help_lists_summary(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        audit.main(["--help"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "--summary" in captured.out


def test_clean_repo_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_clean_repo(tmp_path)
    rc = audit.main(["--repo-root", str(tmp_path), "--summary"])
    captured = capsys.readouterr()

    assert rc == 0
    assert "Alarms: 0" in captured.out
    assert "Categories: none" in captured.out
    assert "core.py" not in captured.out


def test_violating_repo_summary_compact_and_accurate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_violating_repo(tmp_path)

    rc_default = audit.main(["--repo-root", str(tmp_path)])
    default_out = capsys.readouterr().out

    rc_summary = audit.main(["--repo-root", str(tmp_path), "--summary"])
    summary_out = capsys.readouterr().out

    assert rc_default == 0
    assert rc_summary == 0
    assert "Categories:" in summary_out
    assert "DEAD_SHELFWARE_ENGINE: 1" in summary_out
    assert "STUB_HANDLER_IN_PROD: 1" in summary_out
    assert "Affected files" in summary_out
    assert "orphan.py" in summary_out
    assert "api.py" in summary_out
    assert "core.py" not in summary_out
    assert len(summary_out) < len(default_out)


def test_default_output_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_violating_repo(tmp_path)

    rc = audit.main(["--repo-root", str(tmp_path)])
    captured = capsys.readouterr()

    expected = audit._format_human_report(audit.run_borax_stub_audit(tmp_path)) + "\n"
    assert rc == 0
    assert captured.out == expected


def test_summary_preserves_strict_and_fail_on_p0_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_violating_repo(tmp_path)

    rc_strict = audit.main(["--repo-root", str(tmp_path), "--summary", "--strict"])
    _ = capsys.readouterr()
    assert rc_strict == 1

    rc_p0 = audit.main(["--repo-root", str(tmp_path), "--summary", "--fail-on-p0"])
    _ = capsys.readouterr()
    assert rc_p0 == 1
