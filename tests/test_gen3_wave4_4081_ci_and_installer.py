"""Behavioral tests for Wave 4 (4081-A / #4199): pure blood test CI fast-path & atomic PATH installer."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path

import yaml

from fractalpus.native import (
    PathCandidateProbe,
    audit_path_shadowing,
    install_binary_atomic,
)
from fractalpus.native.path_installer import main as installer_main

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "blood-fastpath.yml"


def _make_runnable_shim(directory: Path, stem: str, version_text: str) -> Path:
    """Create a real OS-native runnable script/shim that prints version_text and exits 0."""
    directory.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        path = directory / f"{stem}.cmd"
        path.write_text(f"@echo off\r\necho {version_text}\r\nexit /b 0\r\n", encoding="utf-8")
        return path
    path = directory / stem
    path.write_text(f"#!/bin/sh\necho \"{version_text}\"\nexit 0\n", encoding="utf-8")
    os.chmod(path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return path


def _make_broken_shim(directory: Path, stem: str, *, zero_byte: bool = False) -> Path:
    """Create a real OS-native broken binary/shim (either 0-byte or non-zero exit)."""
    directory.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        path = directory / f"{stem}.cmd"
        if zero_byte:
            path.write_bytes(b"")
        else:
            path.write_text("@echo off\r\necho broken >&2\r\nexit /b 1\r\n", encoding="utf-8")
        return path
    path = directory / stem
    if zero_byte:
        path.write_bytes(b"")
    else:
        path.write_text("#!/bin/sh\necho broken >&2\nexit 1\n", encoding="utf-8")
        os.chmod(path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return path


def _path_env(dirs: list[Path]) -> dict[str, str]:
    sep = ";" if sys.platform == "win32" else ":"
    return {"PATH": sep.join(str(d) for d in dirs)}


def test_blood_fastpath_workflow_contract_is_pure_blood() -> None:
    """Verify .github/workflows/blood-fastpath.yml is valid YAML with zero Python/pytest steps."""
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    assert isinstance(data, dict)

    # Strict read-only permissions and concurrency cancellation.
    assert data["permissions"] == {"contents": "read"}
    assert data["concurrency"]["cancel-in-progress"] is True

    # Triggered on pull_request for fractalpus-native/** and workflow_dispatch.
    triggers = data.get("on") or data.get(True)
    assert isinstance(triggers, dict)
    assert set(triggers).issuperset({"pull_request", "workflow_dispatch"})
    pr_paths = set(triggers["pull_request"]["paths"])
    assert pr_paths.issuperset({"fractalpus-native/**", ".github/workflows/blood-fastpath.yml"})

    # Fast-path job must be pure Blood: zero setup-python actions, zero pytest invocations.
    fast_job = data["jobs"]["blood-fastpath"]
    assert fast_job["env"]["FP_BLOOD_VERSION"] == "0.0.23"
    steps = fast_job["steps"]
    action_uses = [str(step.get("uses", "")) for step in steps]
    run_blocks = [str(step.get("run", "")) for step in steps]
    action_names = {uses.split("@", 1)[0] for uses in action_uses if uses}
    assert action_names.isdisjoint({"actions/setup-python"})
    run_tokens = {token for block in run_blocks for token in block.split()}
    assert run_tokens.isdisjoint({"pytest"})
    verify_steps = [
        step for step in steps if step.get("env", {}).get("BLOOD_DAEMON") == "1"
    ]
    assert len(verify_steps) >= 1
    verify_block = str(verify_steps[0].get("run", ""))
    for crate in (
        "mcp/federation",
        "memory/verify",
        "smartscripts/miner",
        "smartscripts/packs",
        "smartscripts/verify_proofs",
    ):
        assert crate in verify_block


def test_atomic_install_succeeds_with_sha256_and_zero_tmp_leftovers(tmp_path: Path) -> None:
    """Clean install stages, verifies, swaps atomically, returns SHA-256, and leaves no .tmp files."""
    src_dir = tmp_path / "src"
    target_dir = tmp_path / "bin"
    candidate = _make_runnable_shim(src_dir, "fp-tool", "fp-tool 1.2.3")
    expected_sha = hashlib.sha256(candidate.read_bytes()).hexdigest()

    result = install_binary_atomic(
        candidate,
        candidate.name,
        target_dir=target_dir,
        env=_path_env([target_dir]),
        expected_sha256=expected_sha,
    )

    assert result.ok is True
    assert result.shadowing_detected is False
    assert result.rolled_back is False
    assert result.sha256 == expected_sha
    assert Path(result.target_path).is_file()
    leftovers = [p.name for p in target_dir.iterdir() if ".tmp." in p.name or ".bak." in p.name]
    assert leftovers == []


def test_broken_candidate_rejected_before_swap_preserves_healthy_binary(tmp_path: Path) -> None:
    """scar-9e8f2b257eec: broken candidate fails pre-swap and leaves existing healthy binary intact."""
    src_dir = tmp_path / "src"
    target_dir = tmp_path / "bin"

    healthy = _make_runnable_shim(src_dir, "fp-native", "fp-native 1.0.0")
    first = install_binary_atomic(
        healthy,
        healthy.name,
        target_dir=target_dir,
        env=_path_env([target_dir]),
    )
    assert first.ok is True
    healthy_bytes = Path(first.target_path).read_bytes()

    broken = _make_broken_shim(tmp_path / "broken_src", "fp-native", zero_byte=False)
    second = install_binary_atomic(
        broken,
        healthy.name,
        target_dir=target_dir,
        env=_path_env([target_dir]),
    )

    assert second.ok is False
    assert second.shadowing_detected is True
    assert second.healthy_path == first.target_path
    assert Path(first.target_path).read_bytes() == healthy_bytes
    leftovers = [p.name for p in target_dir.iterdir() if ".tmp." in p.name or ".bak." in p.name]
    assert leftovers == []


def test_audit_path_shadowing_detects_broken_earlier_and_passes_healthy_earlier(
    tmp_path: Path,
) -> None:
    """audit_path_shadowing fails closed when an earlier PATH entry is broken and passes when healthy."""
    dir_early = tmp_path / "early"
    dir_late = tmp_path / "late"

    broken_early = _make_broken_shim(dir_early, "fp-cli", zero_byte=True)
    healthy_late = _make_runnable_shim(dir_late, "fp-cli", "fp-cli 2.0.0")

    bad_audit = audit_path_shadowing("fp-cli", env=_path_env([dir_early, dir_late]))
    assert bad_audit.ok is False
    assert bad_audit.shadowing_detected is True
    assert bad_audit.shadowing_path == str(broken_early)
    assert bad_audit.healthy_path == str(healthy_late)

    # Flip PATH order so healthy comes first: must pass cleanly.
    good_audit = audit_path_shadowing("fp-cli", env=_path_env([dir_late, dir_early]))
    assert good_audit.ok is True
    assert good_audit.shadowing_detected is False
    assert good_audit.healthy_path == str(healthy_late)


def test_atomic_install_blocks_when_earlier_path_has_broken_binary(tmp_path: Path) -> None:
    """Installing into target_dir fails closed if an earlier PATH dir has a broken binary."""
    dir_early = tmp_path / "early"
    target_dir = tmp_path / "target"
    src_dir = tmp_path / "src"

    broken_early = _make_broken_shim(dir_early, "fp-guard", zero_byte=True)
    candidate = _make_runnable_shim(src_dir, "fp-guard", "fp-guard 3.0.0")

    res = install_binary_atomic(
        candidate,
        candidate.name,
        target_dir=target_dir,
        env=_path_env([dir_early, target_dir]),
    )
    assert res.ok is False
    assert res.shadowing_detected is True
    assert res.shadowing_path == str(broken_early)
    assert not (target_dir / candidate.name).exists()


def test_rollback_restores_previous_healthy_binary_when_post_swap_fails(tmp_path: Path) -> None:
    """If post-swap verification fails, the previous healthy binary is atomically restored."""
    target_dir = tmp_path / "bin"
    v1 = _make_runnable_shim(tmp_path / "v1", "fp-roll", "fp-roll 1.0.0")
    v2 = _make_runnable_shim(tmp_path / "v2", "fp-roll", "fp-roll 2.0.0")

    first = install_binary_atomic(v1, v1.name, target_dir=target_dir, env=_path_env([target_dir]))
    assert first.ok is True
    v1_bytes = Path(first.target_path).read_bytes()

    def _failing_post_probe(path: Path) -> PathCandidateProbe:
        return PathCandidateProbe(
            path=str(path),
            runnable=False,
            exit_code=1,
            stdout="",
            stderr="simulated post-swap failure",
            size_bytes=path.stat().st_size,
            sha256=None,
            reason="simulated_post_swap_failure",
        )

    second = install_binary_atomic(
        v2,
        v1.name,
        target_dir=target_dir,
        env=_path_env([target_dir]),
        post_swap_probe=_failing_post_probe,
    )
    assert second.ok is False
    assert second.rolled_back is True
    assert Path(first.target_path).read_bytes() == v1_bytes
    leftovers = [p.name for p in target_dir.iterdir() if ".tmp." in p.name or ".bak." in p.name]
    assert leftovers == []


def test_cli_install_json_output(tmp_path: Path, capsys: object) -> None:
    """CLI `install --json` emits valid JSON and exits 0 on a runnable binary."""
    candidate = _make_runnable_shim(tmp_path / "src", "fp-cli-test", "fp-cli-test 1.0")
    target_dir = tmp_path / "bin"
    rc = installer_main(
        ["install", str(candidate), "--target-dir", str(target_dir), "--json"]
    )
    assert rc == 0
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert Path(payload["target_path"]).is_file()
