"""Tests for scripts/scar_to_bench_compiler.py."""

from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "scar_harvester.py"


def _load_compiler() -> ModuleType:
    spec = importlib.util.spec_from_file_location("scar_harvester", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


COMPILER = _load_compiler()


def _sample_scars() -> list[dict]:
    return [
        {
            "id": "scar-p1-b",
            "status": "open",
            "severity": "P1",
            "title": "Second P1 scar",
            "counterexample": "input B breaks",
            "expected_behavior": "handle B cleanly",
            "affected_paths": ["scripts/b.py"],
        },
        {
            "id": "scar-p0-z",
            "status": "open",
            "severity": "P0",
            "title": "P0 scar Z",
            "counterexample": "crash on Z",
            "expected_behavior": "no crash on Z",
            "affected_paths": ["scripts/z.py"],
        },
        {
            "id": "scar-p2-a",
            "status": "open",
            "severity": "P2",
            "title": "Minor P2 scar",
        },
        {
            "id": "scar-p0-fixed",
            "status": "fixed",
            "severity": "P0",
            "title": "Already fixed P0",
        },
        {
            "id": "scar-p1-verified",
            "status": "verified",
            "severity": "P1",
            "title": "Already verified P1",
        },
        {
            "id": "scar-p0-a",
            "status": "open",
            "severity": "P0",
            "title": "P0 scar A",
            "counterexample": "crash on A",
            "expected_behavior": "no crash on A",
            "affected_paths": ["scripts/a.py"],
        },
    ]


def test_dry_run_default_writes_no_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    input_path = tmp_path / "scars.json"
    input_path.write_text(json.dumps(_sample_scars()), encoding="utf-8")
    stubs_dir = tmp_path / "stubs"
    bench_out = tmp_path / "bench" / "draft_bench.json"

    plan = COMPILER.compile_scars(
        _sample_scars(),
        stubs_dir=stubs_dir,
        bench_out=bench_out,
    )
    assert plan["dry_run"] is True
    assert not stubs_dir.exists()
    assert not bench_out.exists()
    assert all(stub["status"] == "planned" for stub in plan["stubs"])

    rc = COMPILER.compiler_main(
        ["--input", str(input_path), "--stubs-dir", str(stubs_dir), "--bench-out", str(bench_out)]
    )
    assert rc == 0
    assert not stubs_dir.exists()
    assert not bench_out.exists()
    stdout_payload = json.loads(capsys.readouterr().out)
    assert stdout_payload["dry_run"] is True


def test_severity_and_status_filtering_and_override() -> None:
    scars = _sample_scars()
    selected = COMPILER.filter_scars(scars)
    ids = [s["id"] for s in selected]
    assert "scar-p2-a" not in ids
    assert "scar-p0-fixed" not in ids
    assert "scar-p1-verified" not in ids
    assert set(ids) == {"scar-p0-a", "scar-p0-z", "scar-p1-b"}

    overridden = COMPILER.filter_scars(scars, statuses=("fixed", "verified"))
    assert [s["id"] for s in overridden] == ["scar-p0-fixed", "scar-p1-verified"]


def test_accepts_scar_pack_list_and_draft_actions_dict(tmp_path: Path) -> None:
    list_path = tmp_path / "scar_pack.json"
    list_path.write_text(json.dumps(_sample_scars()), encoding="utf-8")
    loaded_list = COMPILER.load_scars(list_path)
    assert len(loaded_list) == len(_sample_scars())

    actions_payload = {
        "actions": [
            {
                "scar_id": "act-001",
                "severity": "P0",
                "status": "open",
                "summary": "Action summary title",
                "counterexample": "bad input",
                "expected_behavior": "good output",
            },
            {
                "id": "act-002",
                "severity": "P1",
                "status": "open",
                "title": "Second action",
            },
        ]
    }
    actions_path = tmp_path / "draft_actions.json"
    actions_path.write_text(json.dumps(actions_payload), encoding="utf-8")
    loaded_actions = COMPILER.load_scars(actions_path)
    assert [s["id"] for s in loaded_actions] == ["act-001", "act-002"]
    assert loaded_actions[0]["title"] == "Action summary title"


def test_deterministic_ordering_by_severity_then_id() -> None:
    selected = COMPILER.filter_scars(_sample_scars())
    assert [s["id"] for s in selected] == ["scar-p0-a", "scar-p0-z", "scar-p1-b"]


def test_generated_stub_is_valid_ast_with_skip_marker() -> None:
    scar = {
        "id": "SCAR-42",
        "severity": "P0",
        "status": "open",
        "title": "Quotes 'and' \"stuff\"",
        "counterexample": "line1\nline2",
        "expected_behavior": "does not crash",
        "affected_paths": ["scripts/foo.py", "scripts/bar.py"],
    }
    source = COMPILER.render_pytest_stub(scar)
    ast.parse(source)
    assert (
        '@pytest.mark.skip(reason=\'draft scar regression stub — requires human/PR review\')'
        in source
    )
    assert "def test_scar_scar_42() -> None:" in source


def test_draft_bench_entry_schema() -> None:
    entry = COMPILER.compile_draft_bench_entry(_sample_scars()[0])
    assert entry["draft"] is True
    assert entry["requires_human_review"] is True
    assert entry["id"] == "scar-p1-b"
    assert entry["scar_id"] == "scar-p1-b"
    assert entry["severity"] == "P1"


def test_no_overwrite_safety_and_overwrite_true(tmp_path: Path) -> None:
    stubs_dir = tmp_path / "stubs"
    stubs_dir.mkdir(parents=True)
    target = stubs_dir / "test_scar_scar_p0_a.py"
    sentinel = "# human-edited stub\n"
    target.write_text(sentinel, encoding="utf-8")

    scars = [s for s in _sample_scars() if s["id"] == "scar-p0-a"]

    plan_keep = COMPILER.compile_scars(
        scars, stubs_dir=stubs_dir, dry_run=False, overwrite=False
    )
    assert plan_keep["stubs"][0]["status"] == "skipped_exists"
    assert target.read_text(encoding="utf-8") == sentinel

    plan_overwrite = COMPILER.compile_scars(
        scars, stubs_dir=stubs_dir, dry_run=False, overwrite=True
    )
    assert plan_overwrite["stubs"][0]["status"] == "written"
    assert target.read_text(encoding="utf-8") != sentinel
    ast.parse(target.read_text(encoding="utf-8"))


def test_holdout_pack_refused_for_bench_out_and_stubs_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_path = tmp_path / "scars.json"
    input_path.write_text(json.dumps(_sample_scars()), encoding="utf-8")

    direct_holdout = Path("benchmarks") / "frontier_holdout_pack.json"
    traversal_holdout = Path("benchmarks") / "sub" / ".." / "frontier_holdout_pack.json"

    for bad_path in (direct_holdout, traversal_holdout):
        with pytest.raises(ValueError):
            COMPILER.compile_scars(_sample_scars(), bench_out=bad_path, dry_run=True)
        with pytest.raises(ValueError):
            COMPILER.compile_scars(_sample_scars(), stubs_dir=bad_path, dry_run=True)

        assert COMPILER.compiler_main(["--input", str(input_path), "--bench-out", str(bad_path)]) == 2
        assert "holdout" in capsys.readouterr().err.lower()

        assert COMPILER.compiler_main(["--input", str(input_path), "--stubs-dir", str(bad_path)]) == 2
        assert "holdout" in capsys.readouterr().err.lower()


def test_cli_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    input_path = tmp_path / "scars.json"
    input_path.write_text(json.dumps(_sample_scars()), encoding="utf-8")
    stubs_dir = tmp_path / "stubs"
    bench_out = tmp_path / "draft_bench.json"

    rc_ok = COMPILER.compiler_main(
        [
            "--input",
            str(input_path),
            "--stubs-dir",
            str(stubs_dir),
            "--bench-out",
            str(bench_out),
            "--write",
        ]
    )
    assert rc_ok == 0
    assert bench_out.exists()
    out_data = json.loads(capsys.readouterr().out)
    assert out_data["count"] == 3

    missing_path = tmp_path / "does_not_exist.json"
    rc_missing = COMPILER.compiler_main(["--input", str(missing_path)])
    assert rc_missing == 2
    assert capsys.readouterr().err.strip()
