"""Behavioral parity tests for FG-3 #8929 strangler-fig extraction.

Covers ``fractalpus.strangler_cells.cli_and_fastpath_helpers`` and delegation
from ``fractalpus.rsi.cli`` and ``fractalpus.cli_fastpath``.
"""

from __future__ import annotations

import dataclasses
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus import cli_fastpath
from fractalpus.rsi import cli as rsi_cli
from fractalpus.strangler_cells import cli_and_fastpath_helpers as helpers


def test_helper_cell_zero_circular_import() -> None:
    """Importing the helper cell in a fresh interpreter must not import either monolith."""
    code = (
        "import sys; "
        "import fractalpus.strangler_cells.cli_and_fastpath_helpers as h; "
        "assert 'fractalpus.rsi.cli' not in sys.modules; "
        "assert 'fractalpus.cli_fastpath' not in sys.modules; "
        "assert callable(h.wants_json) and callable(h.fast_deep_merge)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_rsi_cli_delegation_parity_basic_helpers(tmp_path: Path) -> None:
    assert rsi_cli._wants_json(["status", "--json"]) is True
    assert rsi_cli._wants_json(["status"]) is False

    buf = io.StringIO()
    rsi_cli._emit_output({"b": 2, "a": 1}, as_json=True, stream=buf)
    assert json.loads(buf.getvalue()) == {"a": 1, "b": 2}

    buf_text = io.StringIO()
    rsi_cli._emit_output({"a": 1}, as_json=False, text="ok", stream=buf_text)
    assert buf_text.getvalue() == "ok\n"

    assert rsi_cli._parse_csv_or_list(None) == []
    assert rsi_cli._parse_csv_or_list("a, b, ,c") == ["a", "b", "c"]
    assert rsi_cli._parse_csv_or_list(["x,y", " z "]) == ["x", "y", "z"]

    assert rsi_cli._resolve_ops_dir(str(tmp_path), None) == tmp_path / ".ops"
    assert rsi_cli._resolve_ops_dir(str(tmp_path), str(tmp_path / "custom")) == tmp_path / "custom"

    class _FakeViolation(Exception):
        violation_code = "NC-RAIL-99"
        target = "fractalpus/core.py"
        reason = "blocked"

        def __init__(self, message: str) -> None:
            super().__init__(message)
            self.details = {"k": "v"}

    payload = rsi_cli._immutable_violation_payload(_FakeViolation("blocked"))
    assert payload["ok"] is False
    assert payload["exit_code"] == rsi_cli.EXIT_IMMUTABLE_RAIL
    assert payload["violation_code"] == "NC-RAIL-99"
    assert payload["details"] == {"k": "v"}


def test_rsi_cli_counts_and_coercion_helpers(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "events.jsonl"
    assert rsi_cli._count_jsonl_lines(jsonl_path) == 0
    jsonl_path.write_text('{"a": 1}\n\n   \n{"b": 2}\n', encoding="utf-8")
    assert rsi_cli._count_jsonl_lines(jsonl_path) == 2

    assert rsi_cli._coerce_nonneg_int(True) == 0
    assert rsi_cli._coerce_nonneg_int(-3) == 0
    assert rsi_cli._coerce_nonneg_int("7") == 7
    assert rsi_cli._coerce_nonneg_int("bad") == 0

    assert rsi_cli._extract_shadow_eval_count("not-a-dict") == 0
    assert (
        rsi_cli._extract_shadow_eval_count(
            {"results": [{"status": "evaluated"}, {"status": "skipped"}, {"status": "EVALUATED"}]}
        )
        == 2
    )
    assert rsi_cli._extract_shadow_eval_count({"candidates_evaluated": "4"}) == 4
    assert rsi_cli._extract_shadow_eval_count({"status": "evaluated"}) == 1

    assert rsi_cli._is_rollback_effective({"dry_run": True, "rolled_back": True}) is False
    assert rsi_cli._is_rollback_effective({"rolled_back": True}) is True
    assert rsi_cli._is_rollback_effective({"status": "rolled_back"}) is True
    assert rsi_cli._is_rollback_effective({"event_type": "rollback"}) is True
    assert rsi_cli._is_rollback_effective({"status": "noop"}) is False


def test_rsi_cli_diff_and_candidate_helpers(tmp_path: Path) -> None:
    assert rsi_cli._strip_diff_path_prefix("a/foo/bar.py\t2027-01-01") == "foo/bar.py"
    assert rsi_cli._strip_diff_path_prefix("b/baz.py") == "baz.py"
    assert rsi_cli._strip_diff_path_prefix("/dev/null") is None

    before = "line1\nline2\nline3\n"
    diff_text = (
        "diff --git a/sample.txt b/sample.txt\n"
        "--- a/sample.txt\n"
        "+++ b/sample.txt\n"
        "@@ -1,3 +1,3 @@\n"
        " line1\n"
        "-line2\n"
        "+line2_updated\n"
        " line3\n"
    )
    assert rsi_cli._apply_unified_diff_best_effort(before, diff_text) == (
        "line1\nline2_updated\nline3\n"
    )
    assert rsi_cli._apply_unified_diff_best_effort(None, diff_text) is None
    assert rsi_cli._apply_unified_diff_best_effort("mismatch\n", diff_text) is None

    sections = rsi_cli._split_unified_diff_sections(diff_text)
    assert len(sections) == 1
    old_p, new_p, is_del, _ = sections[0]
    assert (old_p, new_p, is_del) == ("sample.txt", "sample.txt", False)

    json_file = tmp_path / "cand.json"
    json_file.write_text('{"target": "a.py"}', encoding="utf-8")
    assert rsi_cli._read_json_mapping_safe(json_file) == {"target": "a.py"}
    json_file.write_text("[1, 2, 3]", encoding="utf-8")
    assert rsi_cli._read_json_mapping_safe(json_file) is None

    assert rsi_cli._collect_candidate_target_paths(
        {"target_paths": ["a.py", "b.py", " "], "target": "a.py"}
    ) == ["a.py", "b.py"]
    assert rsi_cli._collect_candidate_target_paths({"target_paths": "x.py", "target": "y.py"}) == [
        "x.py",
        "y.py",
    ]

    patch_file = tmp_path / "p.diff"
    patch_file.write_text("patch-body", encoding="utf-8")
    assert rsi_cli._read_candidate_diff_text({"diff_text": "inline"}) == "inline"
    assert rsi_cli._read_candidate_diff_text({"patch": "p-inline"}) == "p-inline"
    assert rsi_cli._read_candidate_diff_text({"patch_file": str(patch_file)}) == "patch-body"
    assert rsi_cli._read_candidate_diff_text({}) == ""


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


@pytest.mark.parametrize("raw_val", [None, 0, -1, False, True])
def test_coerce_nonneg_int_edge_cases(raw_val: object) -> None:
    assert helpers.coerce_nonneg_int(raw_val) == 0
