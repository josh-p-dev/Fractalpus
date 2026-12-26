"""Check both serialized artifacts and the paths consumed by bus launch."""

import json
import os
from pathlib import Path
import shlex

import pytest

from fractalpus.architect import compile_parallel_wave
from fractalpus.architect.__main__ import main
from fractalpus.bus import resolve_org_bus


def test_drive_paths_never_become_owned_globs(tmp_path: Path) -> None:
    repo = tmp_path / "tests"
    repo.mkdir()
    sibling = tmp_path / "outside.py"
    sibling.write_text("outside = True\n", encoding="utf-8")
    (repo / "safe.py").write_text("inside = True\n", encoding="utf-8")
    output = tmp_path / "output"
    compile_parallel_wave(
        repo,
        target_files=["safe.py", str(sibling), r"C:\elsewhere\outside.py", "C:outside.py"],
        output_dir=output,
        emit_ledger=False,
    )
    board = json.loads((output / "board_apply_plan.json").read_text(encoding="utf-8"))
    bus = json.loads((output / "bus_launch_manifest.json").read_text(encoding="utf-8"))
    for entries in (board["epics"][0]["sub_issues"], bus["conversations"]):
        assert [entry["owned_globs"] for entry in entries] == [["safe.py"]]
        assert "C:/**" not in str(entries)
        assert "outside.py" not in str(entries)


@pytest.mark.parametrize(
    "filename",
    ["demo & echo AUDIT.py", "demo;echo AUDIT.py"]
    + (["demo|echo AUDIT.py"] if os.name != "nt" else []),
)
def test_filename_stays_one_argument_in_both_artifacts(tmp_path: Path, filename: str) -> None:
    (tmp_path / filename).write_text("x = 1\n", encoding="utf-8")
    out = tmp_path / "output"
    compile_parallel_wave(
        tmp_path, target_files=[filename], hot_lock_loc_threshold=-1,
        output_dir=out, emit_ledger=False,
    )
    board = json.loads((out / "board_apply_plan.json").read_text(encoding="utf-8"))
    bus = json.loads((out / "bus_launch_manifest.json").read_text(encoding="utf-8"))
    issue, = board["epics"][0]["sub_issues"]
    conversation, = bus["conversations"]
    expected = ["fractalpus", "architect", "apply", filename]
    for entry in (issue, conversation):
        assert entry["architect_apply_argv"] == expected
        command = entry["architect_apply_command"]
        assert shlex.split(command) == expected
        assert command != " ".join(expected)
        assert command in issue["body"]
        assert command in Path(conversation["brief_file"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", ["standalone", "briefs", "cli"])
def test_bus_can_read_each_lane_without_an_output_dir(tmp_path: Path, mode: str, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("frontend.py", "backend.py"):
        (repo / name).write_text("value = 42\n", encoding="utf-8")
    if mode == "cli":
        manifest_path = tmp_path / "launch.json"
        status = main([
            "wave-compile", str(repo), "--no-ledger", "--json",
            "--bus-manifest-out", str(manifest_path),
        ])
        assert status == 0
        report = json.loads(capsys.readouterr().out)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        briefs = tmp_path / "briefs" if mode == "briefs" else None
        report = compile_parallel_wave(repo, briefs_dir=briefs, emit_ledger=False)
        manifest = report["bus_launch_manifest"]

    bus = resolve_org_bus()
    assert bus._validate_launch_manifest_schema(manifest) is None
    conversations = manifest["conversations"]
    assert len(conversations) == 2
    assert len({entry["output_dir"] for entry in conversations}) == 2
    expected = {lane["slot"]: lane["brief_markdown"] for lane in report["micro_lanes"]}
    for entry in conversations:
        slot = entry["slot"]
        brief = Path(entry["brief_file"])
        assert brief.is_absolute()
        assert brief.read_text(encoding="utf-8") == expected[slot]
        assert slot in expected[slot]
        output = Path(entry["output_dir"])
        assert output.is_absolute() and output.is_dir()
        resolved, sentinel = bus._validate_and_resolve_output_dir(
            entry["output_dir"], slot=slot, repo_root=repo
        )
        assert resolved == output
        assert Path(sentinel) == output / "DONE.json"
