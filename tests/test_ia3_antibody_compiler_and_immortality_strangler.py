"""Contract tests for IA-3 (#9416) Strangler-Fig extractions.

Verifies:
1. Both extracted helper cells exist and are strictly < 800 LOC.
2. Both original modules are materially reduced below their baselines (1981, 1980).
3. All __all__ public symbols remain present on both original modules.
4. Real behavioral checks for extracted helper functions.
5. Direct imports from both original modules and helper cells succeed without circular errors.
"""

from __future__ import annotations

import argparse
import ast
import importlib
import json
import subprocess
from pathlib import Path

from fractalpus.autopilot import immortality
from fractalpus.commands import verify_falsify_cmd
from fractalpus.graveyard_cells import astra_antibody_compiler
from fractalpus.strangler_cells import (
    astra_antibody_compiler_helpers,
    autopilot_immortality_helpers,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

ANTIBODY_MODULE = REPO_ROOT / "fractalpus" / "graveyard_cells" / "astra_antibody_compiler.py"
ANTIBODY_HELPER = REPO_ROOT / "fractalpus" / "strangler_cells" / "astra_antibody_compiler_helpers.py"
IMMORTALITY_MODULE = REPO_ROOT / "fractalpus" / "autopilot" / "immortality.py"
IMMORTALITY_HELPER = REPO_ROOT / "fractalpus" / "strangler_cells" / "autopilot_immortality_helpers.py"


def _loc(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def test_helper_cells_exist_and_under_800_loc() -> None:
    assert ANTIBODY_HELPER.is_file()
    assert IMMORTALITY_HELPER.is_file()
    assert _loc(ANTIBODY_HELPER) < 800
    assert _loc(IMMORTALITY_HELPER) < 800


def test_original_modules_materially_reduced() -> None:
    assert _loc(ANTIBODY_MODULE) < 1981 - 400
    assert _loc(IMMORTALITY_MODULE) < 1980 - 200


def test_public_all_symbols_preserved() -> None:
    for name in astra_antibody_compiler.__all__:
        assert hasattr(astra_antibody_compiler, name), f"Missing {name} on astra_antibody_compiler"
    for name in immortality.__all__:
        assert hasattr(immortality, name), f"Missing {name} on immortality"


def test_direct_imports_without_circular_errors() -> None:
    for mod_name in (
        "fractalpus.strangler_cells.astra_antibody_compiler_helpers",
        "fractalpus.strangler_cells.autopilot_immortality_helpers",
        "fractalpus.graveyard_cells.astra_antibody_compiler",
        "fractalpus.autopilot.immortality",
    ):
        mod = importlib.import_module(mod_name)
        assert mod is not None


def test_antibody_helper_behaviors() -> None:
    assert astra_antibody_compiler_helpers._normalize_severity("critical") == "P0"
    assert astra_antibody_compiler_helpers._normalize_severity("unknown", default="P2") == "P2"
    assert astra_antibody_compiler_helpers._normalize_globs("a.py, b.py") == ("a.py", "b.py")
    assert astra_antibody_compiler_helpers._is_valid_regex(r"^foo\d+$") is True
    assert astra_antibody_compiler_helpers._is_valid_regex("[unclosed") is False
    assert astra_antibody_compiler_helpers._safe_nonneg_int("42") == 42
    assert astra_antibody_compiler_helpers._safe_nonneg_int(-3, default=7) == 7
    assert astra_antibody_compiler_helpers._has_bucket_a_leak("clean text") is False
    assert astra_antibody_compiler_helpers._strip_file_line("a/b/c.py:123") == "a/b/c.py"
    assert astra_antibody_compiler_helpers._looks_like_file_path("notes.md") is True
    assert astra_antibody_compiler_helpers._looks_like_file_path("# heading") is False

    pred, _ = astra_antibody_compiler_helpers._infer_ast_predicate("avoid bare except:")
    assert pred == "bare_except"

    tree = ast.parse("try:\n    pass\nexcept:\n    pass\n")
    hits = astra_antibody_compiler_helpers._evaluate_ast_predicate(tree, "bare_except")
    assert len(hits) == 1
    assert hits[0][0] == 3

    src = "x = 1  # secret comment\n"
    masked = astra_antibody_compiler_helpers._mask_python_comments_and_docstrings(src, ast.parse(src))
    assert "secret comment" not in masked
    assert "x = 1" in masked


def test_immortality_helper_behaviors(tmp_path: Path) -> None:
    assert autopilot_immortality_helpers._parse_positive_int_pid(123) == 123
    assert autopilot_immortality_helpers._parse_positive_int_pid(0) is None
    assert autopilot_immortality_helpers._parse_positive_int_pid(True) is None
    assert autopilot_immortality_helpers._to_non_negative_int(5) == 5
    assert autopilot_immortality_helpers._to_non_negative_int(-1, default=2) == 2
    assert autopilot_immortality_helpers._to_finite_float("3.5") == 3.5
    assert autopilot_immortality_helpers._to_finite_float("inf") is None
    assert autopilot_immortality_helpers._ps_single_quote("a'b") == "'a''b'"

    pids: list[int] = []
    seen: set[int] = set()
    autopilot_immortality_helpers._collect_pids_from_mapping(
        {"pid": 10, "pids": [10, 20, -1, True]}, pids, seen
    )
    assert pids == [10, 20]

    json_path = tmp_path / "state.json"
    autopilot_immortality_helpers.atomic_write_json(json_path, {"ok": True, "n": 1})
    data, err = autopilot_immortality_helpers._read_json_dict(json_path)
    assert err is None
    assert data == {"ok": True, "n": 1}

    jsonl_path = tmp_path / "events.jsonl"
    autopilot_immortality_helpers.append_jsonl(jsonl_path, {"event": "tick"})
    assert '"event": "tick"' in jsonl_path.read_text(encoding="utf-8")

    health = immortality.DaemonHealthReport(
        healthy=False,
        status="dead_pid",
        reason="gone",
    )
    assert autopilot_immortality_helpers.classify_daemon_failure(health) == "process_dead"


def test_verify_falsify_live_entrypoint_reaches_antibody_helpers(
    tmp_path: Path, capsys: object
) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "def risky() -> int:\n    try:\n        return 1\n    except:\n        return 0\n",
        encoding="utf-8",
    )
    graveyard = tmp_path / "graveyard.jsonl"
    graveyard.write_text(
        json.dumps(
            {
                "id": "scar-ia3-bare-except",
                "title": "avoid bare except:",
                "severity": "critical",
                "file_globs": ["*.py"],
                "reason": "IA-3 live entrypoint behavioral check",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    args = argparse.Namespace(
        json_out=True,
        repo_root=str(tmp_path),
        diff_base="origin/main",
        paths=[str(sample)],
        compile_graveyard=True,
        graveyard_path=str(graveyard),
        findings_json=None,
    )
    exit_code = verify_falsify_cmd.cmd_verify_falsify(args)
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    payload = json.loads(captured.out)

    assert exit_code in (0, 1)
    assert payload["files_scanned"] == ["sample.py"]
    assert payload["active_antibodies"] >= 1
    assert payload["status"] == ("pass" if payload["passed"] else "fail")
    assert "decision_contract" in payload
    assert "decision_effect" in payload
    assert any(
        item.get("file_path") == "sample.py"
        for item in payload["findings"]
    ), f"Expected antibody finding for sample.py, got: {payload}"


def test_no_init_py_modified_in_diff() -> None:
    proc = subprocess.run(
        ["git", "diff", "--name-only", "origin/main...HEAD"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        changed = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        assert all(not p.endswith("__init__.py") for p in changed), f"Unexpected __init__.py edit: {changed}"
