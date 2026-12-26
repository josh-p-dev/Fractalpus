"""Regression tests for #2534: Axis-C Clean-Repo Consumer Crucible unblock for v4.0.0."""

from __future__ import annotations

import argparse
import dataclasses
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import init_smartscripts_cell
from fractalpus.native_cutover import NativeBinaryInstaller
from fractalpus.smartscripts import fleet_ops


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "init"], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Axis-C Test"],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "axis-c@example.invalid"],
        capture_output=True,
        check=True,
    )


def test_init_defers_remote_native_fetch_by_default_and_honors_install_native(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Default Day-0 init must never block on remote GitHub downloads; --install-native opts in."""
    remote_calls: list[str] = []

    def _fake_remote_install(self: Any, version: str, *args: Any, **kwargs: Any) -> Any:
        remote_calls.append(version)
        return dataclasses.make_dataclass(
            "FakeInstall",
            [("ok", bool), ("reason", str), ("tampered", bool), ("binary_path", str)],
        )(ok=True, reason="ok", tampered=False, binary_path=str(tmp_path / "fractalpus-native"))

    monkeypatch.setattr(
        NativeBinaryInstaller,
        "resolve_verified_binary",
        lambda self, target, version=None: (None, None),
    )
    monkeypatch.setattr(
        NativeBinaryInstaller,
        "install_unified_from_github_release",
        _fake_remote_install,
    )
    monkeypatch.setattr(init_smartscripts_cell, "_cli_attr", lambda name, default: (lambda args: 0))
    monkeypatch.delenv("FRACTALPUS_INIT_SYNC_NATIVE_INSTALL", raising=False)
    monkeypatch.delenv("FRACTALPUS_SKIP_NATIVE_AUTO_INSTALL", raising=False)
    monkeypatch.delenv("FRACTALPUS_AIRGAP", raising=False)

    # 1. Default init: zero remote network calls, clean advisory printed.
    args_default = argparse.Namespace(
        repo_dir=str(tmp_path),
        no_smartscripts=True,
        skip_native_binaries=False,
        install_native=False,
        airgap=False,
        json=False,
    )
    rc = init_smartscripts_cell.cmd_init_with_smartscripts(args_default)
    captured = capsys.readouterr()
    assert rc == 0
    assert remote_calls == []
    assert "deferred remote fetch" in captured.out
    assert "fractalpus upgrade --from-github" in captured.out

    # 2. Explicit --install-native: performs verified remote install synchronously.
    args_opt_in = argparse.Namespace(
        repo_dir=str(tmp_path),
        no_smartscripts=True,
        skip_native_binaries=False,
        install_native=True,
        airgap=False,
        json=False,
    )
    rc_opt_in = init_smartscripts_cell.cmd_init_with_smartscripts(args_opt_in)
    captured_opt_in = capsys.readouterr()
    assert rc_opt_in == 0
    assert len(remote_calls) == 1
    assert "[NativeBin] installed" in captured_opt_in.out

    # 3. Parser exposes --install-native with default False.
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    init_smartscripts_cell.register_parser(subparsers)
    parsed_default = parser.parse_args(["init", str(tmp_path)])
    assert parsed_default.install_native is False
    parsed_enabled = parser.parse_args(["init", str(tmp_path), "--install-native"])
    assert parsed_enabled.install_native is True


def test_init_verifies_already_installed_native_binary_locally_without_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When native binary is already installed locally, fast init still verifies it in <2ms."""
    fake_bin = tmp_path / "fractalpus-native"
    fake_bin.write_bytes(b"stub")
    fake_vr = dataclasses.make_dataclass("FakeVR", [("verified", bool)])(verified=True)

    monkeypatch.setattr(
        NativeBinaryInstaller,
        "resolve_verified_binary",
        lambda self, target, version=None: (fake_bin, fake_vr),
    )

    def _forbid_network(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Remote install must not run when binary is already installed")

    monkeypatch.setattr(
        NativeBinaryInstaller,
        "install_unified_from_github_release",
        _forbid_network,
    )
    monkeypatch.setattr(init_smartscripts_cell, "_cli_attr", lambda name, default: (lambda args: 0))

    args = argparse.Namespace(
        repo_dir=str(tmp_path),
        no_smartscripts=True,
        skip_native_binaries=False,
        install_native=False,
        airgap=False,
        json=False,
    )
    rc = init_smartscripts_cell.cmd_init_with_smartscripts(args)
    captured = capsys.readouterr()
    assert rc == 0
    assert "[NativeBin] verified" in captured.out


def test_pre_pr_verify_uses_external_pytest_when_isolated_venv_lacks_pytest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Isolated Fractalpus venv without pytest must invoke external pytest with repo PYTHONPATH."""
    pytest_bin = shutil.which("pytest")
    if not pytest_bin:
        pytest.skip("External pytest executable on PATH is required for this integration test")

    repo = tmp_path / "consumer_polyglot"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_app.py").write_text(
        "from src.app import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _init_git_repo(repo)
    subprocess.run(["git", "-C", str(repo), "add", "."], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], capture_output=True, check=True)

    real_find_spec = importlib.util.find_spec

    def _no_venv_pytest(name: str, package: str | None = None) -> Any:
        if name == "pytest":
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(fleet_ops.importlib.util, "find_spec", _no_venv_pytest)
    monkeypatch.setenv("PYTHONPATH", "")

    res = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), base_ref="HEAD", dry_run=False)
    assert res["exit_code"] == 0, f"Expected pre-pr-verify PASS on clean consumer repo: {res}"
    assert res["checks_passed"] is True
    assert res["all_passed"] is True
    pytest_step = next(r for r in res["results"] if r["name"] == "pytest")
    assert pytest_step["passed"] is True
    assert pytest_step["cmd"][0] == pytest_bin
    assert pytest_step["cmd"][0] != sys.executable
    assert res.get("receipt_path") and Path(res["receipt_path"]).is_file()

    # Negative control: breaking the consumer test MUST fail pre-pr-verify.
    (repo / "tests" / "test_app.py").write_text(
        "from src.app import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 999\n",
        encoding="utf-8",
    )
    res_fail = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), base_ref="HEAD", dry_run=False)
    assert res_fail["exit_code"] != 0
    assert res_fail["checks_passed"] is False
    assert "receipt_path" not in res_fail


def test_pre_pr_verify_smartscript_emits_positive_baseline_savings_only_on_live_pass(
    tmp_path: Path,
) -> None:
    """Live pre-pr-verify execution must emit positive tokens_saved_est; dry_run must emit 0."""
    repo = tmp_path / "consumer_ledger"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "app.py").write_text("def inc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text(
        "from src.app import inc\n\n\ndef test_inc() -> None:\n    assert inc(1) == 2\n",
        encoding="utf-8",
    )
    _init_git_repo(repo)
    subprocess.run(["git", "-C", str(repo), "add", "."], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], capture_output=True, check=True)

    store_dir = repo / ".ops" / "smartscripts"
    fleet_ops.materialize_fleet_scripts(store_dir)

    dry_receipt = fleet_ops.run_fleet_script(
        "pre-pr-verify",
        inputs={"repo_root": str(repo), "base_ref": "HEAD", "dry_run": True},
        store_dir=store_dir,
        sandbox=repo,
        dry_run=True,
    )
    assert dry_receipt.success is True
    assert dry_receipt.tokens_saved_est == 0

    live_receipt = fleet_ops.run_fleet_script(
        "pre-pr-verify",
        inputs={"repo_root": str(repo), "base_ref": "HEAD", "dry_run": False},
        store_dir=store_dir,
        sandbox=repo,
        dry_run=False,
    )
    assert live_receipt.success is True
    assert live_receipt.tokens_saved_est > 0
    assert live_receipt.baseline_tokens_saved > 0

