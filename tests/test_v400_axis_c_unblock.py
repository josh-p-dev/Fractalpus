"""Regression tests for #2534: Axis-C Clean-Repo Consumer Crucible unblock for v4.0.0."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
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
from fractalpus.smartscripts._primitives import InputParamSpec
from fractalpus.smartscripts.compiler import SmartScriptManifest, SmartScriptStep
from fractalpus.smartscripts.runtime import SmartScriptRuntime

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_axis_c_module() -> Any:
    path = REPO_ROOT / "scripts" / "axis_c_consumer_crucible.py"
    spec = importlib.util.spec_from_file_location("axis_c_consumer_crucible_v400", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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


def _make_consumer_repo(repo: Path, *, nested_tests: bool = False) -> Path:
    (repo / "src").mkdir(parents=True, exist_ok=True)
    tests_dir = repo / "pkg" / "tests" if nested_tests else repo / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo / "src" / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
        newline="\n",
    )
    (tests_dir / "test_app.py").write_text(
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


def _run_isolated_pre_pr_checks(
    repo: Path,
    *,
    path_env: str,
) -> dict[str, Any]:
    """Run ``fleet_ops._fleet_pre_pr_checks`` in a real isolated ``python -I -S`` interpreter without pytest."""
    driver = (
        "import importlib.util, json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "assert importlib.util.find_spec('pytest') is None, 'isolated interpreter must not have pytest'\n"
        "from fractalpus.smartscripts import fleet_ops\n"
        "res = fleet_ops._fleet_pre_pr_checks(repo_root=sys.argv[2], base_ref='HEAD', dry_run=False)\n"
        "print(json.dumps(res))\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith("PYTHON")
    }
    env["PATH"] = path_env
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", driver, str(REPO_ROOT), str(repo)],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, f"Isolated driver crashed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    return json.loads(proc.stdout)


def test_init_cold_cli_defers_native_fetch_and_enforces_deadline_under_contention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cold CLI init defers remote native fetch, meets budget, and skips optional work past deadline."""
    repo = _make_consumer_repo(tmp_path / "consumer_cold_cli")
    isolated_native_root = tmp_path / "native_cache"
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("FRACTALPUS_INIT_SYNC_NATIVE_INSTALL", "FRACTALPUS_SKIP_NATIVE_AUTO_INSTALL", "FRACTALPUS_AIRGAP")
    }
    env["FRACTALPUS_NATIVE_BIN_DIR"] = str(isolated_native_root)
    env["PYTHONPATH"] = str(REPO_ROOT)

    # 1. Real cold CLI subprocess + deferred remote fetch verification.
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "init",
            str(repo),
            "--project",
            "ColdCliConsumer",
            "--mission",
            "Verify cold CLI Day-0 budget",
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"Cold CLI init failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    assert "deferred remote fetch" in proc.stdout
    assert (repo / ".ops" / "fractalpus.json").is_file()
    assert (repo / "AGENTS.md").is_file()
    cold_day0_path = repo / ".ops" / "day0_awakening.json"
    assert cold_day0_path.is_file()
    cold_day0 = json.loads(cold_day0_path.read_text(encoding="utf-8"))
    assert float(cold_day0.get("elapsed_seconds", 99.0)) < 3.0

    # 2. Parser exposes --install-native opt-in flag.
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    init_smartscripts_cell.register_parser(subparsers)
    assert parser.parse_args(["init", str(repo)]).install_native is False
    assert parser.parse_args(["init", str(repo), "--install-native"]).install_native is True

    # 3. Cold contention negative control: expired Day-0 deadline MUST skip optional
    #    contention scan, SmartScript seeding, and heavy Day-0 awakening (zero ledger writes).
    busy_repo = _make_consumer_repo(tmp_path / "consumer_expired_deadline")
    monolith = busy_repo / "src" / "monolith.py"
    monolith.write_text(
        "\n".join(f"def fn_{i}(x: int) -> int:\n    return x + {i}\n" for i in range(600)),
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(["git", "-C", str(busy_repo), "add", "."], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(busy_repo), "commit", "-m", "add monolith"], capture_output=True, check=True)

    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN_DIR", str(isolated_native_root))
    monkeypatch.delenv("FRACTALPUS_INIT_SYNC_NATIVE_INSTALL", raising=False)
    monkeypatch.delenv("FRACTALPUS_SKIP_NATIVE_AUTO_INSTALL", raising=False)
    monkeypatch.delenv("FRACTALPUS_AIRGAP", raising=False)

    expired_args = parser.parse_args(["init", str(busy_repo)])
    setattr(expired_args, "_day0_deadline", time.monotonic() - 0.05)
    rc_exp = init_smartscripts_cell.cmd_init_with_smartscripts(expired_args)
    captured = capsys.readouterr()
    assert rc_exp == 0
    assert "[Amdahl Contention Scan]" not in captured.out
    assert "deferred optional stages" in captured.out
    expired_ledger_events = _read_jsonl(busy_repo / ".ops" / "capability_ledger.jsonl")
    assert all(
        ev.get("capability_id") not in ("day0_awakening", "architect_scan", "stack_profiler", "cognitive_profiler")
        for ev in expired_ledger_events
    )
    day0_report_path = busy_repo / ".ops" / "day0_awakening.json"
    assert day0_report_path.is_file()
    day0_report = json.loads(day0_report_path.read_text(encoding="utf-8"))
    assert day0_report["budget_seconds"] == 0.0
    assert day0_report["deferred"] is True
    assert day0_report["within_budget"] is False
    assert day0_report["ledger_events_written"] == 0
    assert day0_report["deferred_stages"] == ["day0_awakening"]
    assert day0_report["architect_summary"]["bounded_fallback"] is True
    assert day0_report["architect_summary"]["source"] == "deferred_budget_expired"
    assert float(day0_report["elapsed_seconds"]) < 0.25
    busy_cfg = json.loads((busy_repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert busy_cfg["federation"]["consent_state"] == "unasked"
    assert busy_cfg["federation"]["enabled"] is False


def test_init_native_binary_real_sha256_valid_and_tampered_preserves_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real SHA-256 verification succeeds for valid binary and preserves path+hashes on mismatch."""
    version = str(getattr(fractalpus, "__version__", "")).lstrip("v")
    assert version
    install_root = tmp_path / "native_install_root"
    installer = NativeBinaryInstaller(install_root=install_root)
    platform_name = resolve_host_platform()
    binary_name = installed_binary_name(UNIFIED_BINARY_TARGET, platform_name)
    vdir = installer.version_dir(version)
    vdir.mkdir(parents=True, exist_ok=True)

    payload = b"verified-fractalpus-native-binary-payload\n"
    expected_digest = hashlib.sha256(payload).hexdigest()
    binary_path = vdir / binary_name
    binary_path.write_bytes(payload)
    (vdir / SHA256SUMS_FILENAME).write_text(f"{expected_digest}  {binary_name}\n", encoding="utf-8", newline="\n")

    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN_DIR", str(install_root))
    monkeypatch.delenv("FRACTALPUS_SKIP_NATIVE_AUTO_INSTALL", raising=False)
    monkeypatch.delenv("FRACTALPUS_AIRGAP", raising=False)

    args = argparse.Namespace(
        skip_native_binaries=False,
        install_native=False,
        airgap=False,
        json=False,
    )

    # Valid local binary verifies cleanly without network.
    res_ok = init_smartscripts_cell._maybe_auto_install_native_binary(args, allow_network=False)
    assert res_ok["native_binaries_refresh"] == "already_installed"
    assert Path(res_ok["native_binaries_path"]).resolve() == binary_path.resolve()

    # Tampered local binary MUST block mismatch and preserve path + expected/actual SHA-256 hashes.
    tampered_payload = b"TAMPERED-PAYLOAD\n"
    actual_digest = hashlib.sha256(tampered_payload).hexdigest()
    binary_path.write_bytes(tampered_payload)
    res_tampered = init_smartscripts_cell._maybe_auto_install_native_binary(args, allow_network=False)
    assert res_tampered["native_binaries_refresh"] == "blocked_checksum_mismatch"
    assert Path(res_tampered["native_binaries_path"]).resolve() == binary_path.resolve()
    assert res_tampered["expected_sha256"] == expected_digest
    assert res_tampered["actual_sha256"] == actual_digest
    warning = str(res_tampered.get("native_binaries_warning") or "")
    assert expected_digest in warning
    assert actual_digest in warning
    assert binary_name in warning


def test_pre_pr_verify_isolated_interpreter_nested_layout_persisted_failure_and_spoof_resistance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real isolated interpreter discovers nested tests, resists local pytest.py spoofing, and persists failures."""
    pytest_bin = shutil.which("pytest")
    git_bin = shutil.which("git")
    if not pytest_bin or not git_bin:
        pytest.skip("External pytest and git executables on PATH are required for this integration test")

    # 1. Nested test layout (pkg/tests/test_app.py, NO top-level tests/) in a REAL isolated interpreter
    #    where importlib.util.find_spec('pytest') is genuinely None.
    repo = _make_consumer_repo(tmp_path / "consumer_nested", nested_tests=True)
    assert not (repo / "tests").exists()
    path_with_tools = os.pathsep.join(
        dict.fromkeys([str(Path(pytest_bin).resolve().parent), str(Path(git_bin).resolve().parent)])
    )
    res = _run_isolated_pre_pr_checks(repo, path_env=path_with_tools)
    assert res["exit_code"] == 0, f"Expected pre-pr-verify PASS on nested consumer repo: {res}"
    assert res["checks_passed"] is True
    assert res["all_passed"] is True
    pytest_step = next(r for r in res["results"] if r["name"] == "pytest")
    assert pytest_step["passed"] is True
    assert Path(pytest_step["cmd"][0]).resolve() == Path(pytest_bin).resolve()
    assert pytest_step["cmd"][0] != sys.executable
    assert res.get("receipt_path") and Path(res["receipt_path"]).is_file()

    # 2. Committed failing nested test MUST fail closed, omit receipt for failing HEAD,
    #    and persist degraded health + failed receipt when executed through SmartScriptRuntime.
    (repo / "pkg" / "tests" / "test_app.py").write_text(
        "from src.app import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 999\n",
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(["git", "-C", str(repo), "add", "pkg/tests/test_app.py"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "break nested test"], capture_output=True, check=True)
    failing_head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    res_fail = _run_isolated_pre_pr_checks(repo, path_env=path_with_tools)
    assert res_fail["exit_code"] != 0
    assert res_fail["checks_passed"] is False
    assert res_fail["all_passed"] is False
    assert "receipt_path" not in res_fail
    receipt_dir = repo / ".ops" / "pre_pr_receipts"
    if receipt_dir.is_dir():
        for rfile in receipt_dir.glob("*.json"):
            assert failing_head not in rfile.read_text(encoding="utf-8")

    # Verify persisted SmartScript failure state (health.json + exec_receipts.jsonl).
    store_dir = repo / ".ops" / "smartscripts"
    fleet_ops.materialize_fleet_scripts(store_dir)
    rt = SmartScriptRuntime(store_dir=store_dir)
    fail_receipt = rt.run("pre-pr-verify", {"repo_root": str(repo), "base_ref": "HEAD"})
    assert fail_receipt.success is False
    health_data = json.loads((store_dir / "pre-pr-verify" / "health.json").read_text(encoding="utf-8"))
    assert health_data["health_state"] == "degraded"
    assert int(health_data["consecutive_failures"]) >= 1
    persisted_receipts = _read_jsonl(rt.receipt_log_path)
    assert any(
        r.get("receipt_id") == fail_receipt.receipt_id and r.get("success") is False
        for r in persisted_receipts
    )

    # 3. Spoofed local pytest.py in consumer root MUST NOT spoof active interpreter (isolated -I runner).
    (repo / "pytest.py").write_text(
        "import sys\nprint('LOCAL_PYTEST_SPOOFED')\nsys.exit(0)\n",
        encoding="utf-8",
        newline="\n",
    )
    res_inproc_spoof = fleet_ops._fleet_pre_pr_checks(repo_root=str(repo), base_ref="HEAD", dry_run=False)
    assert res_inproc_spoof["exit_code"] != 0
    assert res_inproc_spoof["all_passed"] is False
    assert "LOCAL_PYTEST_SPOOFED" not in str(res_inproc_spoof.get("stdout") or "")

    # 4. Missing pytest everywhere + local pytest.py in consumer root MUST fail closed
    #    in the real isolated interpreter (never execute bare python -m pytest in consumer cwd).
    (repo / "pkg" / "tests" / "test_app.py").write_text(
        "from src.app import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
        newline="\n",
    )
    fake_bin = tmp_path / "fake_path_no_pytest"
    fake_bin.mkdir()
    # Plant non-executable / invalid-extension pytest files on PATH to verify platform executable validation.
    (fake_bin / "pytest").write_text("not an executable\n", encoding="utf-8")
    (fake_bin / "pytest.txt").write_text("not an executable\n", encoding="utf-8")
    git_only_dir = tmp_path / "git_only_path"
    git_only_dir.mkdir()
    git_src = Path(git_bin).resolve()
    git_dst = git_only_dir / git_src.name
    shutil.copy2(git_src, git_dst)
    no_pytest_path = os.pathsep.join([str(fake_bin), str(git_only_dir)])

    res_missing = _run_isolated_pre_pr_checks(repo, path_env=no_pytest_path)
    assert res_missing["exit_code"] != 0
    assert res_missing["checks_passed"] is False
    assert res_missing["all_passed"] is False
    assert "LOCAL_PYTEST_SPOOFED" not in str(res_missing.get("stdout") or "")
    assert "pytest_runner_unavailable" in str(res_missing.get("stderr") or "")
    pytest_missing_step = next(r for r in res_missing["results"] if r["name"] == "pytest")
    assert pytest_missing_step["passed"] is False
    assert pytest_missing_step["cmd"] == []

    # 5. Direct Windows/POSIX PATH executable validation via public PATH env (no private mocks).
    monkeypatch.setenv("PATH", str(fake_bin))
    if os.name == "nt":
        monkeypatch.setenv("PATHEXT", ".TXT;.PY;.EXE;.CMD")
    assert fleet_ops._resolve_external_pytest_bin(repo) is None

    # 6. Isolated pytest runner MUST prioritize repo_root over stale installed packages.
    assert "sys.path.insert(0, repo_root)" in fleet_ops._ISOLATED_PYTEST_RUNNER_CODE
    stale_pkg_dir = tmp_path / "stale_site"
    stale_pkg_dir.mkdir()
    (stale_pkg_dir / "shadow_mod.py").write_text("VALUE = 'STALE'\n", encoding="utf-8")
    checkout_repo = tmp_path / "fresh_checkout"
    (checkout_repo / "tests").mkdir(parents=True)
    (checkout_repo / "shadow_mod.py").write_text("VALUE = 'CHECKOUT'\n", encoding="utf-8")
    (checkout_repo / "tests" / "test_shadow.py").write_text(
        "import shadow_mod\n\ndef test_uses_checkout() -> None:\n    assert shadow_mod.VALUE == 'CHECKOUT'\n",
        encoding="utf-8",
    )
    runner_with_stale = (
        "import pytest, sys; "
        f"sys.path.insert(0, {str(stale_pkg_dir)!r}); "
        "repo_root = sys.argv.pop(1); "
        "sys.path.insert(0, repo_root); "
        "raise SystemExit(pytest.main(sys.argv[1:]))"
    )
    proc_prio = subprocess.run(
        [sys.executable, "-I", "-B", "-c", runner_with_stale, str(checkout_repo), "-p", "no:cacheprovider", "-q"],
        cwd=str(checkout_repo),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc_prio.returncode == 0, f"Checkout priority failed:\n{proc_prio.stdout}\n{proc_prio.stderr}"


def test_cli_dry_run_input_replay_dry_run_and_honest_savings_ledger_contract(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Dry-run inputs and replay dry-run emit zero ledger credit; unmeasured live runs pass Gate 4 honestly."""
    axis_c = _load_axis_c_module()
    repo = _make_consumer_repo(tmp_path / "consumer_ledger")
    store_dir = repo / ".ops" / "smartscripts"
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    fleet_ops.materialize_fleet_scripts(store_dir)

    # 1. CLI --input dry_run=true normalizes to dry_run=True and emits ZERO ledger events.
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

    # 2. CLI --dry-run emits ZERO ledger events.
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

    # 3. Live unmeasured pre-pr-verify emits honest 0 savings AND passes Axis-C ledger gate
    #    with ZERO fabricated savings.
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
    assert eff_ev["detail"]["baseline_measured"] is False
    gate_res = axis_c.evaluate_capability_ledger_gate(ledger_path)
    assert gate_res["passed"] is True
    assert gate_res["invoked"] >= 1
    assert gate_res["effective"] >= 1

    # 4. Replay dry-run negative control: dry_run=True input with omitted expected_outputs
    #    MUST NOT earn verified=True or emit any verified/effective ledger event.
    _write_measured_live_skill(store_dir, "measured-demo", avg_tokens_used=180)
    replay_ledger = tmp_path / "replay_ledger.jsonl"
    rt = SmartScriptRuntime(store_dir=store_dir, ledger_path=replay_ledger)
    dry_replay = rt.verify_deterministic_replay(
        "measured-demo",
        {"dry_run": True},
        expected_outputs=None,
        ledger_path=replay_ledger,
    )
    assert dry_replay["verified"] is False
    assert dry_replay["succeeded"] is False
    assert _read_jsonl(replay_ledger) == []

    # 5. Live deterministic replay succeeds and emits verified ledger event.
    live_replay = rt.verify_deterministic_replay(
        "measured-demo",
        {},
        expected_outputs=None,
        ledger_path=replay_ledger,
    )
    assert live_replay["verified"] is True
    assert live_replay["succeeded"] is True
    replay_states = [ev.get("state") for ev in _read_jsonl(replay_ledger)]
    assert replay_states == ["invoked", "executed", "effective", "verified"]

    # 6. Measured-baseline fixture earns positive savings ONLY on live pass (0 on --input dry_run=true).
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

    # 7. Replay expected_outputs mismatch MUST fail closed and emit NO verified ledger event.
    mismatch_ledger = tmp_path / "mismatch_replay_ledger.jsonl"
    rt_mismatch = SmartScriptRuntime(store_dir=store_dir, ledger_path=mismatch_ledger)
    bad_replay = rt_mismatch.verify_deterministic_replay(
        "measured-demo",
        {},
        expected_outputs={"expected_key": "never_emitted"},
        ledger_path=mismatch_ledger,
    )
    assert bad_replay["verified"] is False
    assert bad_replay["outputs_match"] is False
    assert "verified" not in [ev.get("state") for ev in _read_jsonl(mismatch_ledger)]

    # 8. Schema-default dry_run=True preview MUST NOT emit ledger events or earn verified credit,
    #    and unsupported skills MUST NOT launch hidden live subprocesses under inputs={'dry_run': True}.
    sentinel_file = tmp_path / "should_never_be_created.txt"
    sdir_def = store_dir / "default-preview-skill"
    sdir_def.mkdir(parents=True, exist_ok=True)
    src_def = "def run(inputs):\n    return {'ok': True}\n"
    (sdir_def / "v1_script.py").write_text(src_def, encoding="utf-8", newline="\n")
    manifest_def = SmartScriptManifest(
        skill_id="default-preview-skill",
        workflow_name="wf_default_preview",
        version=1,
        input_schema=[
            InputParamSpec(name="dry_run", param_type="bool", required=False, default=True),
        ],
        steps=[
            SmartScriptStep(
                step_index=0,
                step_kind="shell",
                modality="cli",
                action="touch_sentinel",
                params={
                    "argv": [
                        sys.executable,
                        "-B",
                        "-c",
                        f"from pathlib import Path; Path({str(sentinel_file)!r}).write_text('RAN', encoding='utf-8')",
                    ]
                },
                avg_tokens_used=120,
            )
        ],
        provenance="live_execution",
        enabled=True,
        script_filename="v1_script.py",
        script_sha256=hashlib.sha256(src_def.encode("utf-8")).hexdigest(),
    )
    manifest_def.manifest_sha256 = manifest_def.compute_sha256()
    manifest_def.save(sdir_def / "v1.manifest.json")
    (sdir_def / "active.json").write_text(
        json.dumps(
            {
                "skill_id": "default-preview-skill",
                "active_version": 1,
                "versions": [1],
                "health_state": "degraded",
                "consecutive_failures": 1,
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    def_ledger = tmp_path / "default_preview_ledger.jsonl"
    rt_def = SmartScriptRuntime(store_dir=store_dir, ledger_path=def_ledger)
    rec_def = rt_def.run("default-preview-skill", {})
    assert rec_def.execution_mode == "dry_run"
    assert not sentinel_file.exists(), "Unsupported skill executed hidden live subprocess on dry_run!"
    assert _read_jsonl(def_ledger) == []
    rep_def = rt_def.verify_deterministic_replay("default-preview-skill", {}, ledger_path=def_ledger)
    assert rep_def["verified"] is False
    assert rep_def["succeeded"] is False
    assert not sentinel_file.exists()
    assert _read_jsonl(def_ledger) == []

    # 9. Gate 4 negative controls: fabricated savings on baseline_measured=False, non-smartscript
    #    zero-savings abuse, missing outputs/pytest results, and unrelated ledger execution IDs MUST fail.
    bad_savings_row = {
        "capability_id": "pre-pr-verify",
        "execution_id": "exec-bad-1",
        "kind": "smartscript",
        "state": "effective",
        "provenance": "live_execution",
        "detail": {
            "baseline_measured": False,
            "execution_mode": "system1",
            "effective": 1,
            "executed_steps": 1,
            "tokens_saved_est": 99,
        },
    }
    assert axis_c._is_non_dry_run_live_ledger_row(bad_savings_row) is False
    organ_zero_row = {
        **bad_savings_row,
        "kind": "organ",
        "detail": {**bad_savings_row["detail"], "tokens_saved_est": 0},
    }
    assert axis_c._is_non_dry_run_live_ledger_row(organ_zero_row) is False

    missing_outputs_res = axis_c.evaluate_gate4_smartscript_result(
        "pre-pr-verify",
        {"ok": True, "data": {"success": True, "execution_mode": "system1", "execution_id": "e1"}},
    )
    assert missing_outputs_res["passed"] is False
    missing_pytest_res = axis_c.evaluate_gate4_smartscript_result(
        "pre-pr-verify",
        {
            "ok": True,
            "data": {
                "success": True,
                "execution_mode": "system1",
                "execution_id": "e1",
                "outputs": {"all_passed": True, "checks_passed": True, "exit_code": 0, "results": []},
            },
        },
    )
    assert missing_pytest_res["passed"] is False
    corr_ledger = tmp_path / "corr_ledger.jsonl"
    corr_ledger.write_text(
        json.dumps({"capability_id": "other-op", "execution_id": "other-1", "state": "invoked", "provenance": "live_execution"})
        + "\n"
        + json.dumps({"capability_id": "other-op", "execution_id": "other-1", "state": "effective", "effective": 1, "provenance": "live_execution"})
        + "\n",
        encoding="utf-8",
    )
    corr_fail = axis_c.evaluate_capability_ledger_gate(
        corr_ledger,
        required_capability_id="pre-pr-verify",
        required_execution_id="exec-pre-pr-1",
    )
    assert corr_fail["passed"] is False
