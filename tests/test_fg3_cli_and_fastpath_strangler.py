"""Behavioral parity tests for FG-3 #8929 strangler-fig extraction.

Covers ``fractalpus.strangler_cells.cli_and_fastpath_helpers`` and delegation
from ``fractalpus.cli_fastpath``.
"""

from __future__ import annotations

import dataclasses
import subprocess
import sys
from pathlib import Path

from fractalpus import cli_fastpath
from fractalpus.strangler_cells import cli_and_fastpath_helpers as helpers


def test_helper_cell_zero_circular_import() -> None:
    """Importing the helper cell in a fresh interpreter must not import cli_fastpath."""
    code = (
        "import sys; "
        "import fractalpus.strangler_cells.cli_and_fastpath_helpers as h; "
        "assert 'fractalpus.cli_fastpath' not in sys.modules; "
        "assert callable(h.fast_deep_merge) and callable(h.to_jsonable)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_fastpath_delegation_parity(tmp_path: Path) -> None:
    assert cli_fastpath._has_plugin_markers(str(tmp_path)) is False
    assert cli_fastpath._has_full_plugin_markers(str(tmp_path)) is False
    (tmp_path / "fractalpus.config.json").write_text("{}", encoding="utf-8")
    assert cli_fastpath._has_plugin_markers(str(tmp_path)) is True
    assert cli_fastpath._has_full_plugin_markers(str(tmp_path)) is False
    (tmp_path / "scripts").mkdir()
    assert cli_fastpath._has_full_plugin_markers(str(tmp_path)) is True

    (tmp_path / "plugin.json").write_text(
        '\ufeff{"version": " 1.2.3 "}', encoding="utf-8"
    )
    assert cli_fastpath._read_version_from_plugin_json_fast(str(tmp_path)) == "1.2.3"

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "4.5.6"\n', encoding="utf-8"
    )
    assert cli_fastpath._read_version_from_pyproject_fast(str(tmp_path)) == "4.5.6"

    assert cli_fastpath.is_root_help_fast([]) == (False, False)
    assert cli_fastpath.is_root_help_fast(["--help"]) == (True, False)
    assert cli_fastpath.is_root_help_fast(["-h", "--all"]) == (True, True)
    assert cli_fastpath.is_root_help_fast(["status", "--help"]) == (False, False)

    merged = cli_fastpath._fast_deep_merge({"a": {"x": 1, "y": 2}, "b": 3}, {"a": {"y": 9}})
    assert merged == {"a": {"x": 1, "y": 9}, "b": 3}

    cfg = tmp_path / "cfg.json"
    cfg.write_text('\ufeff{"ok": true}', encoding="utf-8")
    assert cli_fastpath._fast_read_json_dict(cfg) == {"ok": True}

    assert cli_fastpath._normalize_fast_exit_code(None) == 0
    assert cli_fastpath._normalize_fast_exit_code(True) == 0
    assert cli_fastpath._normalize_fast_exit_code(False) == 1
    assert cli_fastpath._normalize_fast_exit_code(7) == 7
    assert cli_fastpath._normalize_fast_exit_code("err") == 1

    @dataclasses.dataclass
    class _Sample:
        path: Path
        items: set[str]

    assert cli_fastpath._to_jsonable(_Sample(path=Path("a"), items={"x"})) == {
        "path": "a",
        "items": ["x"],
    }

    assert helpers.format_bus_root_help_from_subcommands([]) is None
    rendered = helpers.format_bus_root_help_from_subcommands([("send", "Send a message")])
    assert rendered is not None
    assert "send" in rendered
    assert "Send a message" in rendered
    assert helpers.utc_now_iso().endswith("+00:00")
