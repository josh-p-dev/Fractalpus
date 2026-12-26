"""Regression tests for #2534: Axis-C Clean-Repo Consumer Crucible unblock for v4.0.0."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import fractalpus
from fractalpus.commands import init_smartscripts_cell
from fractalpus.native_cutover.installer import (
    SHA256SUMS_FILENAME,
    UNIFIED_BINARY_TARGET,
    NativeBinaryInstaller,
    installed_binary_name,
    resolve_host_platform,
)
from fractalpus.smartscripts import __main__ as smartscripts_cli
from fractalpus.smartscripts import fleet_ops
from fractalpus.smartscripts.compiler import SmartScriptManifest, SmartScriptStep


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


def _make_consumer_repo(repo: Path) -> Path:
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo / "src" / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "tests" / "test_app.py").write_text(
        "from src.app import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
        newline="\n",
    )
    _init_git_repo(repo)
    subprocess.run(["git", "-C", str(repo), "add", "."], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], capture_output=True, check=True)
    return repo


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_measured_live_skill(store_dir: Path, skill_id: str, *, avg_tokens_used: int) -> Path:
    sdir = store_dir / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    script_src = "def run(inputs):\n    return {'ok': True}\n"
    (sdir / "v1_script.py").write_text(script_src, encoding="utf-8", newline="\n")
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=f"wf_{skill_id}",
        version=1,
        steps=[
            SmartScriptStep(
                step_index=0,
                step_kind="shell",
                modality="cli",
                action="run_python",
                params={"argv": [sys.executable, "-B", "-c", "print('measured_ok')"]},
                avg_tokens_used=avg_tokens_used,
            )
        ],
        provenance="live_execution",
        enabled=True,
        script_filename="v1_script.py",
        script_sha256=hashlib.sha256(script_src.encode("utf-8")).hexdigest(),
    )
    manifest.manifest_sha256 = manifest.compute_sha256()
    manifest.save(sdir / "v1.manifest.json")
    (sdir / "active.json").write_text(
        json.dumps(
            {
                "skill_id": skill_id,
                "active_version": 1,
                "versions": [1],
                "health_state": "healthy",
                "consecutive_failures": 0,
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    return sdir


def test_init_defers_remote_native_fetch_by_default_and_honors_install_native_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real Day-0 init defers remote native downloads by default; --install-native opts in."""
    repo = _make_consumer_repo(tmp_path / "consumer_init")
    isolated_native_root = tmp_path / "native_cache"
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN_DIR", str(isolated_native_root))
    monkeypatch.delenv("FRACTALPUS_INIT_SYNC_NATIVE_INSTALL", raising=False)
    monkeypatch.delenv("FRACTALPUS_SKIP_NATIVE_AUTO_INSTALL", raising=False)
    monkeypatch.delenv("FRACTALPUS_AIRGAP", raising=False)

    # 1. Default init in an isolated temp repo runs real init_cell.cmd_init without network fetch.
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    init_smartscripts_cell.register_parser(subparsers)
    parsed_default = parser.parse_args(["init", str(repo), "--no-smartscripts"])
    assert parsed_default.install_native is False

    info_default = init_smartscripts_cell._maybe_auto_install_native_binary(
        parsed_default, allow_network=False
    )
    assert info_default["native_binaries_refresh"] == "deferred_day0_budget"
    assert "fractalpus upgrade --from-github" in info_default["native_binaries_hint"]

    # 2. Parser exposes --install-native opt-in flag.
    parsed_enabled = parser.parse_args(["init", str(repo), "--install-native"])
    assert parsed_enabled.install_native is True

    # 3. Full real cmd_init_with_smartscripts creates .ops/ and AGENTS.md without error.
    rc = init_smartscripts_cell.cmd_init_with_smartscripts(parsed_default)
    assert rc == 0
    assert (repo / ".ops" / "fractalpus.json").is_file()
    assert (repo / "AGENTS.md").is_file()


def test_init_native_binary_real_sha256_valid_and_tampered_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real SHA-256 verification succeeds for valid local binary and blocks tampered binaries."""
    version = str(getattr(fractalpus, "__version__", "")).lstrip("v")
    assert version
    install_root = tmp_path / "native_install_root"
    installer = NativeBinaryInstaller(install_root=install_root)
    platform_name = resolve_host_platform()
    binary_name = installed_binary_name(UNIFIED_BINARY_TARGET, platform_name)
    vdir = installer.version_dir(version)
    vdir.mkdir(parents=True, exist_ok=True)

    payload = b"verified-fractalpus-native-binary-payload\n"
    digest = hashlib.sha256(payload).hexdigest()
    binary_path = vdir / binary_name
    binary_path.write_bytes(payload)
    (vdir / SHA256SUMS_FILENAME).write_text(f"{digest}  {binary_name}\n", encoding="utf-8", newline="\n")

    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN_DIR", str(install_root))
    monkeypatch.delenv("FRACTALPUS_SKIP_NATIVE_AUTO_INSTALL", raising=False)
    monkeypatch.delenv("FRACTALPUS_AIRGAP", raising=False)

    args = argparse.Namespace(
        skip_native_binaries=False,
        install_native=False,
        airgap=False,
        json=False,
    )

    # Valid local binary must verify cleanly without network.
    res_ok = init_smartscripts_cell._maybe_auto_install_native_binary(args, allow_network=False)
    assert res_ok["native_binaries_refresh"] == "already_installed"
    assert Path(res_ok["native_binaries_path"]).resolve() == binary_path.resolve()

    # Tampered local binary MUST surface blocked_checksum_mismatch (never deferred_day0_budget).
    binary_path.write_bytes(b"TAMPERED-PAYLOAD\n")
    res_tampered = init_smartscripts_cell._maybe_auto_install_native_binary(args, allow_network=False)
    assert res_tampered["native_binaries_refresh"] == "blocked_checksum_mismatch"
    assert res_tampered.get("native_binaries_warning")


def test_pre_pr_verify_uses_external_pytest_and_fails_closed_when_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Isolated venv without pytest uses external pytest; missing pytest everywhere fails closed."""
    pytest_bin = shutil.which("pytest")
    if not pytest_bin:
        pytest.skip("External pytest executable on PATH is required for this integration test")

    repo = _make_consumer_repo(tmp_path / "consumer_polyglot")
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
    assert Path(pytest_step["cmd"][0]).resolve() == Path(pytest_bin).resolve()
    assert pytest_step["cmd"][0] != sys.executable
    assert res.get("receipt_path") and Path(res["receipt_path"]).is_file()

    # Negative control 1: committed failing test MUST fail pre-pr-verify.
    (repo / "tests" / "test_app.py").write_text(
        "from src.app import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 999\n",
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(["git", "-C", str(repo), "add", "tests/test_app.py"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "break test"], capture_output=True, check=True)
    res_fail = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), base_ref="HEAD", dry_run=False)
    assert res_fail["exit_code"] != 0
    assert res_fail["checks_passed"] is False
    assert res_fail["all_passed"] is False
    assert "receipt_path" not in res_fail

    # Negative control 2: missing pytest everywhere MUST fail closed (never silently pass).
    (repo / "tests" / "test_app.py").write_text(
        "from src.app import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setattr(fleet_ops, "_resolve_external_pytest_bin", lambda _root: None)
    checks = fleet_ops._detect_consumer_test_checks(
        repo,
        [],
        skip_pytest=False,
        has_xdist_fn=lambda: False,
    )
    assert any(name == "pytest" for name, _cmd in checks)


def test_cli_dry_run_input_and_honest_savings_ledger_contract(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI --input dry_run=true and --dry-run emit zero ledger events; unmeasured scripts emit 0 savings."""
    repo = _make_consumer_repo(tmp_path / "consumer_ledger")
    store_dir = repo / ".ops" / "smartscripts"
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    fleet_ops.materialize_fleet_scripts(store_dir)

    # 1. CLI --input dry_run=true MUST normalize to dry_run=True and emit ZERO ledger events.
    rc_input_dry = smartscripts_cli.main(
        [
            "run",
            "pre-pr-verify",
            "--store-dir",
            str(store_dir),
            "--sandbox",
            str(repo),
            "--input",
            "base_ref=HEAD",
            "--input",
            "dry_run=true",
            "--json",
        ]
    )
    out_input_dry = json.loads(capsys.readouterr().out)
    assert rc_input_dry == 0
    assert out_input_dry["data"]["execution_mode"] == "dry_run"
    assert out_input_dry["data"]["tokens_saved_est"] == 0
    assert out_input_dry["data"]["baseline_tokens_saved"] == 0
    assert _read_jsonl(ledger_path) == []

    # 2. CLI --dry-run MUST also emit ZERO ledger events.
    rc_flag_dry = smartscripts_cli.main(
        [
            "run",
            "pre-pr-verify",
            "--store-dir",
            str(store_dir),
            "--sandbox",
            str(repo),
            "--input",
            "base_ref=HEAD",
            "--dry-run",
            "--json",
        ]
    )
    out_flag_dry = json.loads(capsys.readouterr().out)
    assert rc_flag_dry == 0
    assert out_flag_dry["data"]["execution_mode"] == "dry_run"
    assert out_flag_dry["data"]["tokens_saved_est"] == 0
    assert _read_jsonl(ledger_path) == []

    # 3. Live unmeasured pre-pr-verify emits honest 0 savings AND live invoked/executed/effective events.
    rc_live = smartscripts_cli.main(
        [
            "run",
            "pre-pr-verify",
            "--store-dir",
            str(store_dir),
            "--sandbox",
            str(repo),
            "--input",
            "base_ref=HEAD",
            "--json",
        ]
    )
    out_live = json.loads(capsys.readouterr().out)
    assert rc_live == 0
    assert out_live["data"]["execution_mode"] == "system1"
    assert out_live["data"]["tokens_saved_est"] == 0
    assert out_live["data"]["baseline_tokens_saved"] == 0
    events = _read_jsonl(ledger_path)
    states = [ev.get("state") for ev in events if ev.get("capability_id") == "pre-pr-verify"]
    assert states == ["invoked", "executed", "effective"]
    eff_ev = next(ev for ev in events if ev.get("state") == "effective")
    assert eff_ev["detail"]["effective"] == 1
    assert eff_ev["detail"]["tokens_saved_est"] == 0

    # 4. Measured-baseline fixture earns positive savings ONLY on live pass (0 on --input dry_run=true).
    _write_measured_live_skill(store_dir, "measured-demo", avg_tokens_used=180)
    rc_m_dry = smartscripts_cli.main(
        [
            "run",
            "measured-demo",
            "--store-dir",
            str(store_dir),
            "--sandbox",
            str(repo),
            "--input",
            "dry_run=true",
            "--json",
        ]
    )
    out_m_dry = json.loads(capsys.readouterr().out)
    assert rc_m_dry == 0
    assert out_m_dry["data"]["execution_mode"] == "dry_run"
    assert out_m_dry["data"]["tokens_saved_est"] == 0

    rc_m_live = smartscripts_cli.main(
        [
            "run",
            "measured-demo",
            "--store-dir",
            str(store_dir),
            "--sandbox",
            str(repo),
            "--json",
        ]
    )
    out_m_live = json.loads(capsys.readouterr().out)
    assert rc_m_live == 0
    assert out_m_live["data"]["execution_mode"] == "system1"
    assert out_m_live["data"]["tokens_saved_est"] == 180
    assert out_m_live["data"]["baseline_tokens_saved"] == 180
