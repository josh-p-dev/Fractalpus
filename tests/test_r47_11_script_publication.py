"""Check interrupted sleep publication with the runtime's real SmartScript reader."""

import json
import os
from pathlib import Path
import subprocess

import pytest

from fractalpus.consolidation.sleep_engine import run_post_wave_consolidation
from fractalpus.smartscripts.runtime import SmartScriptStore


def test_interrupted_promotion_preserves_active_script_and_retry_skips_orphans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "user.name=Test", "-c", "user.email=test@example.org",
            "commit", "--allow-empty", "-m", "base",
        ],
        check=True,
    )
    ops = tmp_path / "ops"
    ops.mkdir()
    store = SmartScriptStore(ops / "smartscripts", include_builtin=False)
    skill = "sample"
    directory = store.skill_dir(skill)
    pointer = directory / "active.json"

    def publish(wave: str, command: str) -> dict:
        rows = [
            {
                "trajectory_id": f"{wave}-{i}",
                "workflow_name": skill,
                "succeeded": True,
                "commands": [command],
            }
            for i in range(2)
        ]
        (ops / "trajectories.wal.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        receipt = run_post_wave_consolidation(repo, ops_dir=ops, wave_id=wave)
        return receipt["stages"]["trajectory_distillation"]

    assert publish("first", "pytest -q tests/test_first.py")["activated_count"] == 1
    first, manifest_path, script_path = store.load_manifest(skill)
    assert first.version == 1
    original = {path: path.read_bytes() for path in (pointer, manifest_path, script_path)}
    replace = os.replace

    def interrupt_activation(src: str | Path, dst: str | Path) -> None:
        if Path(dst) == pointer:
            raise PermissionError("interrupted pointer swap")
        return replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt_activation)
        failed = publish("second", "pytest -q tests/test_second.py")
    assert failed["status"] == "error"
    assert "interrupted pointer swap" in failed["error"]
    assert all(path.read_bytes() == before for path, before in original.items())
    current, _, script = store.load_manifest(skill)
    assert current.version == 1
    assert current.verify_integrity(script) == (True, "ok")
    orphan, orphan_manifest, orphan_script = store.load_manifest(skill, version=2)
    assert orphan.verify_integrity(orphan_script) == (True, "ok")
    orphan_bytes = (orphan_manifest.read_bytes(), orphan_script.read_bytes())

    assert publish("retry", "pytest -q tests/test_second.py")["activated_count"] == 1
    latest, _, script = store.load_manifest(skill)
    assert latest.version == 3 and latest.parent_version == 1
    assert latest.verify_integrity(script) == (True, "ok")
    assert latest.steps[0].action == "pytest -q tests/test_second.py"
    assert (orphan_manifest.read_bytes(), orphan_script.read_bytes()) == orphan_bytes
    assert manifest_path.read_bytes() == original[manifest_path]
    assert script_path.read_bytes() == original[script_path]
