"""Behavioral parity & invariant tests for FS-3 #9015 strangler-fig extraction.

Covers:
- fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers
- delegation parity with fractalpus.smartscripts.__main__
- delegation parity with fractalpus.squads.speciation_engine
- isolation (zero circular imports / no monolith import on load)
- hygiene (no datetime.UTC, no UTF-8 BOM, no invented concurrency caps)
"""

from __future__ import annotations

import inspect
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.smartscripts import __main__ as cli_main
from fractalpus.squads import speciation_engine as spec_eng
from fractalpus.strangler_cells import smartscript_cli_and_speciation_helpers as helpers

HELPER_PATH = Path("fractalpus/strangler_cells/smartscript_cli_and_speciation_helpers.py")


# ---------------------------------------------------------------------------
# smartscripts/__main__ parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("true", True),
        ("TRUE", True),
        ("false", False),
        ("False", False),
        ("42", 42),
        ("-7", -7),
        ("3.14", 3.14),
        ("hello", "hello"),
    ],
)
def test_parse_typed_value_parity(raw: str, expected: object) -> None:
    assert helpers.parse_typed_value(raw) == expected
    assert cli_main._parse_typed_value(raw) == expected


def test_parse_conditions_parity() -> None:
    raw = [
        "status=ok",
        "retries=3",
        '{"name":"c1","field_path":"exit_code","op":"eq","value":0}',
        "   ",
    ]
    direct = cli_main._parse_conditions(raw)
    assert len(direct) == 3
    assert direct[0].field_path == "status"
    assert direct[0].expected == "ok"
    assert direct[1].expected == 3
    assert direct[2].operator == "equals"
    assert direct[2].expected == 0

    with pytest.raises(ValueError, match="Invalid condition"):
        cli_main._parse_conditions(["not-valid"])


def test_parse_value_for_schema_type_parity() -> None:
    cases = [
        ("123", "str", "123"),
        ("123", "int", 123),
        ("abc", "int", "abc"),
        ("2.5", "float", 2.5),
        ("true", "bool", True),
        ("false", "bool", False),
        ("maybe", "bool", "maybe"),
        ("[1, 2]", "list", [1, 2]),
        ('{"a": 1}', "dict", {"a": 1}),
        ("42", None, 42),
    ]
    for raw, schema_type, expected in cases:
        assert helpers.parse_value_for_schema_type(raw, schema_type) == expected
        assert cli_main._parse_value_for_schema_type(raw, schema_type) == expected


def test_parse_inputs_parity() -> None:
    pairs = ['{"flag": true}', "count=5", "label=99"]
    schema = {"count": "int", "label": "str"}
    expected = {"flag": True, "count": 5, "label": "99"}
    assert helpers.parse_inputs(pairs, schema_types=schema) == expected
    assert cli_main._parse_inputs(pairs, schema_types=schema) == expected

    with pytest.raises(ValueError, match="expected key=value"):
        cli_main._parse_inputs(["bad"])


def test_strip_leading_dashdash_parity() -> None:
    assert cli_main._strip_leading_dashdash(["--", "a", "b"]) == ["a", "b"]
    assert helpers.strip_leading_dashdash(["a", "b"]) == ["a", "b"]
    assert helpers.strip_leading_dashdash(None) == []


def test_split_cmd_string_parity() -> None:
    cmd = r'python -c "print(\"hi\")" C:\path\to\file'
    assert helpers.split_cmd_string_windows(cmd) == cli_main._split_cmd_string_windows(cmd)
    assert helpers.split_cmd_string("echo 'hello world'", is_windows=False) == [
        "echo",
        "hello world",
    ]
    assert cli_main._split_cmd_string("", is_windows=False) == []


def test_extract_input_schema_summary_parity() -> None:
    manifest = SimpleNamespace(
        input_schema=[
            {"name": "repo", "type": "str", "required": True, "description": "Repo path"},
            SimpleNamespace(name="dry", param_type="bool", required=False, default=True, description=""),
        ]
    )
    direct = helpers.extract_input_schema_summary(manifest)
    delegated = cli_main._extract_input_schema_summary(manifest)
    assert direct == delegated
    assert direct[0]["description"] == "Repo path"
    assert "description" not in direct[1]


def test_compute_gear_breakdown_parity() -> None:
    manifest = SimpleNamespace(
        steps=[
            {"gear": "S0"},
            {"tier": "1"},
            {"gear": "S2"},
            {"step_kind": "jev_triage", "modality": "text"},
            {"step_kind": "llm_reason", "modality": ""},
            SimpleNamespace(gear=None, tier=None, step_kind="shell", modality="cli"),
        ]
    )
    expected = {"S0": 2, "S1": 2, "S2": 2}
    assert helpers.compute_gear_breakdown(manifest) == expected
    assert cli_main._compute_gear_breakdown(manifest) == expected


# ---------------------------------------------------------------------------
# squads/speciation_engine parity
# ---------------------------------------------------------------------------


def test_speciation_scalar_and_slug_helpers_parity() -> None:
    assert helpers.slugify("Rust / Win32 GH!") == "rust-win32-gh"
    assert spec_eng._slugify("   ") == "domain"
    assert spec_eng._squad_id_for_domain("Godot") == "godot-squad"
    assert spec_eng._squad_id_for_domain("godot-squad") == "godot-squad"
    assert spec_eng._tokenize("A ab foo_bar 123") == {"ab", "foo_bar", "123"}
    assert spec_eng._as_float("1.5") == 1.5
    assert spec_eng._as_float(True, 9.0) == 9.0
    assert spec_eng._as_float(float("nan"), -1.0) == -1.0
    assert spec_eng._as_str_tuple(["a", "", "b"]) == ("a", "b")
    assert spec_eng._normalize_rel_path(r".\src\a.py") == "src/a.py"
    assert spec_eng._canon_token("  Foo_Bar ") == "foo-bar"
    assert spec_eng._utc_now_iso().endswith("Z")


def test_directory_glob_and_signal_tokens_parity() -> None:
    assert spec_eng._directory_glob_for_files([], "fallback/**") == "fallback/**"
    assert spec_eng._directory_glob_for_files(["a/b.py"], "fb") == "a/b.py"
    assert spec_eng._directory_glob_for_files(["pkg/x.py", "pkg/y.py"], "fb") == "pkg/**"
    assert spec_eng._file_has_signal_token("src/godot/main.gd", ("godot", "unity")) is True
    assert spec_eng._file_has_signal_token("src/app.py", ("godot", "unity")) is False


def test_normalize_outcome_row_parity() -> None:
    row = {
        "event_id": "e1",
        "squad_id": "godot-squad",
        "task_family": "BUGFIX",
        "overlay_id": "ov-1",
        "overlay_ids": ["ov-0"],
        "passed": True,
        "cost_usd": "0.25",
        "latency_sec": "1.2",
    }
    direct = helpers.normalize_outcome_row(row)
    delegated = spec_eng._normalize_outcome_row(row)
    assert delegated["role_id"] == "godot-squad"
    assert delegated["verified_pass"] is True
    assert delegated["overlay_ids"] == ["ov-0", "ov-1"]
    assert delegated["token_cost_usd"] == 0.25
    assert delegated["latency_sec"] == 1.2
    assert direct["verified_pass"] == delegated["verified_pass"]


def test_glob_helpers_parity() -> None:
    assert spec_eng._is_glob_broader("src/**", "src/pkg/a.py") is True
    assert spec_eng._is_glob_broader("src/pkg/**", "src/a.py") is False
    assert spec_eng._canonicalize_disjoint_globs(["src/", "src/a.py", "tests/**"]) == (
        "src/**",
        "tests/**",
    )
    slices = spec_eng._derive_disjoint_builder_globs(
        "demo-squad",
        [],
        explicit_globs=["src/a/**", "src/b/**"],
    )
    assert len(slices) == 2
    assert slices[0][1] == ("src/a/**",)
    assert slices[1][1] == ("src/b/**",)


# ---------------------------------------------------------------------------
# Isolation & Hygiene invariants
# ---------------------------------------------------------------------------


def test_public_signatures_preserved() -> None:
    assert list(inspect.signature(cli_main._parse_inputs).parameters) == [
        "pairs",
        "schema_types",
    ]
    assert list(inspect.signature(cli_main._split_cmd_string).parameters) == [
        "cmd_opt",
        "is_windows",
    ]
    assert list(inspect.signature(spec_eng._derive_disjoint_builder_globs).parameters) == [
        "squad_id",
        "domain_files",
        "explicit_globs",
    ]


def test_helper_imports_in_isolation_without_monoliths() -> None:
    code = (
        "import sys; "
        "import fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers as h; "
        "assert 'fractalpus.smartscripts.__main__' not in sys.modules; "
        "assert 'fractalpus.squads.speciation_engine' not in sys.modules; "
        "assert h.slugify('OK') == 'ok'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_helper_hygiene_invariants() -> None:
    import ast

    raw = HELPER_PATH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM detected"
    text = raw.decode("utf-8")
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "datetime":
            assert all(alias.name != "UTC" for alias in node.names)
        if isinstance(node, ast.Attribute) and node.attr == "UTC":
            raise AssertionError("datetime.UTC usage detected in helper module")
    assert not re.search(r"\b(HARD_CAP_|MAX_WORKERS|MAX_TABS)\b", text)
