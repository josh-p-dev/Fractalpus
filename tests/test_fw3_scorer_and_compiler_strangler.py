"""Behavioral parity tests for FW-3 #9043 strangler-fig extraction.

Verifies pure helpers extracted into
``fractalpus.strangler_cells.scorer_and_compiler_helpers`` and their delegated
entry points in ``dual_blade_scope_scorer`` and ``wave_compiler``.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from fractalpus.architect import wave_compiler as wc
from fractalpus.epistemic_calibration import dual_blade_scope_scorer as dbss
from fractalpus.strangler_cells import scorer_and_compiler_helpers as helpers


def test_scorer_scalar_and_path_helpers_parity() -> None:
    assert helpers.clamp01(-0.5) == 0.0
    assert helpers.clamp01(0.42) == 0.42
    assert helpers.clamp01(2.5) == 1.0
    assert dbss._clamp01(0.42) == helpers.clamp01(0.42)

    items = ["b", "a", "b", "c", "a"]
    assert helpers.dedupe_keep_order(items) == ["b", "a", "c"]
    assert dbss._dedupe_keep_order(items) == ["b", "a", "c"]

    assert helpers.normalize_scorer_path(r".\fractalpus\foo.py") == "fractalpus/foo.py"
    assert dbss._normalize_path(r".\fractalpus\foo.py") == "fractalpus/foo.py"

    assert helpers.is_test_path("tests/test_example.py") is True
    assert helpers.is_test_path("pkg/example_test.py") is True
    assert helpers.is_test_path("fractalpus/core.py") is False
    assert helpers.is_init_path("fractalpus/__init__.py") is True
    assert helpers.is_init_path("fractalpus/core.py") is False


def test_scorer_ast_stub_and_hunk_helpers() -> None:
    stub_src = "def placeholder():\n    pass\n"
    real_src = "def real(x):\n    return x + 1\n"
    stub_fn = ast.parse(stub_src).body[0]
    real_fn = ast.parse(real_src).body[0]
    assert isinstance(stub_fn, ast.FunctionDef)
    assert isinstance(real_fn, ast.FunctionDef)
    assert helpers.is_stub_function_node(stub_fn) is True
    assert helpers.is_stub_function_node(real_fn) is False

    hunks = [
        [
            (1, "def foo():"),
            (2, "    pass"),
            (3, "def test_reject_bad():"),
            (4, "    with pytest.raises(ValueError):"),
            (5, "        raise ValueError('bad')"),
        ]
    ]
    fns, classes, tests, assertions, neg_tests, stubs, warnings = helpers.parse_python_hunks(
        "src/mod.py", hunks
    )
    assert "foo" in fns
    assert "test_reject_bad" in tests
    assert classes == []
    assert assertions >= 1
    assert neg_tests >= 1
    assert "foo" in stubs
    assert warnings == []


def test_scorer_diff_comment_and_deferral_helpers() -> None:
    assert helpers.is_valid_unified_diff("") is True
    assert helpers.is_valid_unified_diff("diff --git a/x.py b/x.py\n@@ -1 +1 @@\n+pass\n") is True
    assert helpers.is_valid_unified_diff("plain prose without diff headers") is False
    assert dbss.is_valid_unified_diff("@@ -1 +1 @@") is True

    assert helpers.strip_py_comment("x = '#not a comment'  # real comment") == "x = '#not a comment'  "

    findings = dbss._scan_text_for_deferrals(
        "no deferred to v2 here; skip for now in this PR",
        file_path="src/a.py",
        line_number=12,
    )
    assert len(findings) == 1
    assert findings[0].evidence == "skip for now"
    assert findings[0].severity == "P1"

    p0 = dbss._scan_text_for_deferrals(
        "shipping a phase 2 stub",
        file_path="src/b.py",
        line_number=7,
    )
    assert len(p0) == 1
    assert p0[0].severity == "P0"


def test_scorer_numeric_and_threshold_extractors() -> None:
    lines = [(10, "coverage >= 0.85"), (11, "# ignored = 99"), (12, "max_error <= 0.05")]
    extracted = helpers.extract_numeric_assignments(lines)
    assert extracted["coverage"] == [(10, ">=", 0.85)]
    assert extracted["max_error"] == [(12, "<=", 0.05)]
    assert "ignored" not in extracted

    ops = helpers.extract_brief_threshold_ops("Maintain min_precision >= 0.90 and min_tests >= 5")
    assert ops["min_precision"] == ">="
    assert "min_tests" not in ops


def test_compiler_fs_and_token_helpers(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "payload.json"
    written_path = helpers.atomic_write_json(target, {"ok": True, "count": 3})
    assert Path(written_path).exists()
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True, "count": 3}

    text_file = tmp_path / "sample.py"
    text_file.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    assert helpers.count_file_lines(text_file) == 3
    assert helpers.estimate_file_tokens(text_file) >= 1
    assert helpers.count_file_lines(tmp_path / "missing.py") == 0
    assert helpers.estimate_file_tokens(tmp_path / "missing.py") == 0


def test_compiler_discovery_and_import_edges(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("import pkg.b\n", encoding="utf-8")
    (tmp_path / "pkg" / "b.py").write_text("VALUE = 1\n", encoding="utf-8")
    files, lang_counts = wc._discover_polyglot_files(tmp_path, None, include_tests=False)
    assert files == ["pkg/a.py", "pkg/b.py"]
    assert lang_counts == {"python": 2}

    edges = helpers.extract_regex_import_edges(
        tmp_path,
        files,
        ext_to_lang=wc.POLYGLOT_EXT_TO_LANG,
        normalize_rel_path_fn=wc._normalize_rel_path,
        py_import_re=re.compile(r"^\s*(?:from\s+(\S+)\s+import\s+|import\s+(.+))"),
        ts_import_re=wc._TS_IMPORT_RE,
        gd_load_re=wc._GD_LOAD_RE,
        blood_import_re=wc._BLOOD_IMPORT_RE,
        rs_use_re=wc._RS_USE_RE,
        go_import_re=wc._GO_IMPORT_RE,
    )
    assert ("pkg/a.py", "pkg/b.py") in edges


def test_compiler_lane_planning_and_summary_helpers(tmp_path: Path) -> None:
    assert helpers.normalize_epic_issue_int("#9037") == 9037
    assert helpers.normalize_epic_issue_int("0") is None
    assert helpers.normalize_epic_issue_int(True) is None

    reasons = helpers.detect_hot_lock_reasons(
        lines=1200,
        import_fan_in=4,
        commit_touches=5,
        is_dispatch_hub=True,
        hot_lock_loc_threshold=800,
        hot_lock_fan_in_churn_threshold=10,
    )
    assert len(reasons) == 3

    lane = {
        "slot": "lane_1",
        "title": "Sample Lane",
        "stage": 3,
        "owned_globs": ["src/a.py"],
        "files": ["src/a.py"],
        "depends_on": [],
        "brief_path": "briefs/lane_1.md",
        "output_dir": "out/lane_1",
        "brief_markdown": "# Lane Brief: lane_1",
        "squad_binding": {"squad_id": "core", "role": "builder", "domain": "core"},
    }
    brief = helpers.render_lane_brief(lane, epic_description="Epic FW", epic_issue=9037)
    assert "# Lane Brief: lane_1" in brief
    assert "#9037" in brief

    board = wc._build_board_apply_plan(
        epic_description="Epic FW",
        epic_issue_int=9037,
        stage0_lanes=[],
        micro_lanes=[lane],
        repo_slug="owner/repo",
    )
    assert board["epics"][0]["existing_issue"] == 9037
    assert len(board["epics"][0]["sub_issues"]) == 1

    manifest = wc._build_bus_launch_manifest(
        run_id="run-1",
        root=tmp_path,
        epic_issue_int=9037,
        parent_cid="parent-1",
        granularity="micro",
        stage0_lanes=[],
        micro_lanes=[lane],
        repo_slug="owner/repo",
        voi_priority_map={"src/a.py": 0.75},
    )
    assert manifest["conversations"][0]["voi_priority"] == 0.75

    summary = wc.format_wave_compile_summary(
        {
            "repo_root": tmp_path.as_posix(),
            "granularity": "micro",
            "file_count": 2,
            "lane_count": 1,
            "stage0_strangler_count": 0,
            "micro_lane_count": 1,
            "disjoint_verified": True,
            "overlap_count": 0,
            "native_architect": {"engine": "python_fallback", "used_native": False},
        }
    )
    assert "Disjoint: OK" in summary
    assert "2 files -> 1 lanes" in summary
