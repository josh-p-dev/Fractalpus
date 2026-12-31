"""Behavioral tests for SmartScript motif miner & graduation pipeline hardening (#6118)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.smartscripts.graduation_pipeline import (
    scrub_trajectory_text,
    verify_zero_leaks,
)
from fractalpus.smartscripts.miner import (
    _slugify,
    _strip_paths_and_boilerplate,
    compile_motif_to_store,
    mine_traces,
)


def _synthetic_win_home(user: str) -> str:
    return "C:" + "\\Users\\" + user + "\\repo\\scripts\\run.py"


def _synthetic_win_drive() -> str:
    return "D:" + "\\workspace\\proj\\build.py"


def _synthetic_posix_home(user: str) -> str:
    return "/" + "home/" + user + "/proj/run.sh"


def _synthetic_macos_home(user: str) -> str:
    return "/" + "Users/" + user + "/dev/check.py"


def test_strip_paths_and_boilerplate_removes_machine_paths_and_shell_wrappers() -> None:
    win_cmd = f"powershell -NoProfile -Command Set-Location {_synthetic_win_drive()}; python {_synthetic_win_home('alice')}"
    cleaned_win = _strip_paths_and_boilerplate(win_cmd)
    assert "C:" not in cleaned_win
    assert "D:" not in cleaned_win
    assert "alice" not in cleaned_win
    assert "powershell" not in cleaned_win.lower()
    assert "set-location" not in cleaned_win.lower()

    posix_cmd = f"bash -c cd {_synthetic_posix_home('bob')} && python {_synthetic_macos_home('carol')}"
    cleaned_posix = _strip_paths_and_boilerplate(posix_cmd)
    assert "bob" not in cleaned_posix
    assert "carol" not in cleaned_posix
    assert "bash" not in cleaned_posix.lower()


def test_slugify_crystallizes_clean_kebab_slug_without_path_leaks() -> None:
    raw = f"cmd /c {_synthetic_win_home('devuser')} pytest -q"
    slug = _slugify(raw)
    assert slug
    assert "devuser" not in slug
    assert "users" not in slug
    assert "cmd" not in slug
    assert "pytest" in slug


def test_scrub_trajectory_text_zero_leaks_for_home_paths_and_tokens() -> None:
    fake_tok = "sk" + "-" + "1234567890abcdef"
    sample = (
        f"python {_synthetic_win_home('jdoe')} "
        f"--alt {_synthetic_posix_home('jdoe')} "
        f"--mac {_synthetic_macos_home('jdoe')} "
        f"--token {fake_tok}"
    )
    scrubbed, report = scrub_trajectory_text(sample)
    assert report.clean is True
    assert report.leaks_remaining == 0
    assert verify_zero_leaks(scrubbed) == 0
    assert "jdoe" not in scrubbed
    assert fake_tok not in scrubbed


def test_mine_traces_and_compile_motif_strips_paths_in_skill_id(tmp_path: Path) -> None:
    traces_path = tmp_path / "cognitive_traces.jsonl"
    store_dir = tmp_path / "store"
    win_script = _synthetic_win_home("testuser")
    rows: list[dict[str, object]] = []
    for sess in ("s1", "s2", "s3"):
        rows.append(
            {
                "schema_version": "2.0",
                "session_id": sess,
                "tool_name": "read_file",
                "command_skeleton": f"read_file {win_script}",
                "exit_code": 0,
            }
        )
        rows.append(
            {
                "schema_version": "2.0",
                "session_id": sess,
                "tool_name": "grep_search",
                "command_skeleton": f"grep_search {_synthetic_posix_home('testuser')}",
                "exit_code": 0,
            }
        )
    traces_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    result = mine_traces(traces_path, store_dir=store_dir, min_support=3, no_jev=True)
    assert result["admitted_count"] >= 1
    motif = result["admitted"][0]
    assert "testuser" not in motif["label"]
    assert "users" not in motif["label"]

    compiled = compile_motif_to_store(motif["motif_id"], store_dir=store_dir)
    assert "testuser" not in compiled["skill_id"]
    assert Path(compiled["manifest_path"]).is_file()


def test_compile_motif_to_store_fails_closed_for_missing_motif(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    with pytest.raises(KeyError):
        compile_motif_to_store("motif-does-not-exist", store_dir=store_dir)
