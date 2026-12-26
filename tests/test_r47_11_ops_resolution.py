"""Close-wave must write sleep receipts beside the target repository's handoff."""

import argparse
import json
from pathlib import Path
import subprocess

import pytest

from fractalpus.bus.close_wave import run_post_wave_consolidation


@pytest.mark.parametrize("override", ["", "manual ops"])
def test_sleep_anchors_config_and_cli_ops_to_target_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "user.json"))
    for var in (
        "FRACTALPUS_DISABLE_POST_WAVE_SLEEP",
        "FRACTALPUS_OPS_RUNTIME_DIR",
        "FRACTALPUS_CONFIG",
    ):
        monkeypatch.delenv(var, raising=False)
    repo = tmp_path / "Repo A"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True)
    subprocess.run(
        [
            "git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--allow-empty", "-m", "initial",
        ],
        check=True,
    )
    (repo / ".ops").mkdir()
    configured = str(Path("custom") / "runtime ops")
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": configured}, "privacy": {"airgap_mode": False}}),
        encoding="utf-8",
    )

    receipt = run_post_wave_consolidation(
        argparse.Namespace(repo_root=str(repo), ops_dir=override, wave="paths")
    )

    expected = repo / (override or configured)
    assert Path(receipt["ops_dir"]) == expected.resolve()
    on_disk = expected / "consolidation" / "post_wave_paths_receipt.json"
    assert json.loads(on_disk.read_text(encoding="utf-8")) == receipt
    assert not (tmp_path / (override or configured)).exists()
    assert not (repo / ".ops" / "consolidation").exists()
