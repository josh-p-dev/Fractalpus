"""ONB-TRUTH-4 (#9950): Cold dummy-repo lock.pip_debris & live_probes verification.

Real temp git repo tests (zero mock-to-behavior slop, zero invented caps).
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import time
from contextlib import redirect_stdout
from pathlib import Path

from fractalpus.commands.cli_cells import doctor_caps_cell
from fractalpus.doctor_cells import locks as doctor_locks
from fractalpus.live_probes import run_live_probes


def _init_dummy_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)


def test_lock_pip_debris_fast_and_catches_tmp_and_tilde_debris(tmp_path: Path) -> None:
    repo = tmp_path / "dummy_repo"
    _init_dummy_git_repo(repo)

    fake_sp = tmp_path / "site-packages"
    pkg_dir = fake_sp / "fractalpus"
    pkg_dir.mkdir(parents=True)

    tmp_dir_debris = fake_sp / "pip-uninstall-abc123.tmp"
    tmp_dir_debris.mkdir()
    (tmp_dir_debris / "stale.bin").write_text("x", encoding="utf-8")

    tmp_file_debris = fake_sp / "fractalpus-temp.tmp"
    tmp_file_debris.write_text("partial", encoding="utf-8")

    tilde_debris = fake_sp / "~-fractalpus-0.1.0.dist-info"
    tilde_debris.mkdir()

    # Non-debris entries must remain untouched.
    normal_tilde = fake_sp / "~user"
    normal_tilde.mkdir()
    normal_pkg = pkg_dir / "commands"
    normal_pkg.mkdir()

    # Pruned large directory under .ops must not slow down or pollute lock debris scan.
    pruned_nm = repo / ".ops" / "node_modules" / "pkg"
    pruned_nm.mkdir(parents=True)
    (pruned_nm / "ignored.lock.lock").write_text("999999:0\n", encoding="utf-8")

    t0 = time.perf_counter()
    warn_res = doctor_locks._check_lock_pip_debris(
        repo,
        {"apply_fix": False, "plugins_dir": fake_sp},
    )
    elapsed_s = time.perf_counter() - t0

    assert elapsed_s < 1.0, f"lock.pip_debris took {elapsed_s:.3f}s (expected < 1.0s)"
    assert warn_res["status"] == "warn"
    assert warn_res["fixable"] is True

    reported = {Path(p).resolve() for p in warn_res["evidence"]["debris"]}
    assert tmp_dir_debris.resolve() in reported
    assert tmp_file_debris.resolve() in reported
    assert tilde_debris.resolve() in reported
    assert normal_tilde.resolve() not in reported
    assert normal_pkg.resolve() not in reported
    assert not warn_res["evidence"].get("double_lock_debris")

    fix_res = doctor_locks._check_lock_pip_debris(
        repo,
        {"apply_fix": True, "plugins_dir": fake_sp},
    )
    assert fix_res["status"] == "fixed"
    assert not tmp_dir_debris.exists()
    assert not tmp_file_debris.exists()
    assert not tilde_debris.exists()
    assert normal_tilde.is_dir()
    assert normal_pkg.is_dir()


def test_lock_pip_debris_skips_python_prefix_root_when_lib_site_packages_exists(
    tmp_path: Path,
) -> None:
    prefix_root = tmp_path / "py_prefix"
    real_sp = prefix_root / "Lib" / "site-packages"
    real_sp.mkdir(parents=True)
    debris_in_real_sp = real_sp / "pip-partial.tmp"
    debris_in_real_sp.mkdir()

    # Stray file at prefix root should not be scanned when Lib/site-packages exists.
    stray_prefix_tmp = prefix_root / "pip-not-sp.tmp"
    stray_prefix_tmp.mkdir()

    found = doctor_locks._scan_pip_debris_dirs([prefix_root, real_sp])
    resolved = {p.resolve() for p in found}
    assert debris_in_real_sp.resolve() in resolved
    assert stray_prefix_tmp.resolve() not in resolved


def test_live_probes_clean_fresh_downstream_repo_has_zero_failures(tmp_path: Path) -> None:
    repo = tmp_path / "fresh_cold_repo"
    _init_dummy_git_repo(repo)

    report = run_live_probes(repo_root=repo, include_network=False)
    summary = report["summary"]
    assert summary.get("FAILED", 0) == 0, report["probes"]
    assert summary.get("TIMED_OUT", 0) == 0, report["probes"]
    assert report["mandatory_failures"] == []

    by_id = {p["id"]: p for p in report["probes"]}
    assert by_id["canary.live_contract"]["status"] == "PRESENT_ONLY"
    assert by_id["organ.runtime_activation"]["status"] == "PRESENT_ONLY"
    # Honest status: offline probes must NOT claim LIVE_VERIFIED; pre_pr_verify runs real execution.
    assert by_id["jev.gates_offline"]["status"] == "OFFLINE_READY"
    assert by_id["memory.prior_art_consult"]["status"] == "OFFLINE_READY"
    assert by_id["smartscript.pre_pr_verify"]["status"] in {
        "LIVE_VERIFIED",
        "AVAILABLE",
        "CLI_REACHABLE",
    }


def test_capabilities_verify_live_fails_strictly_on_corrupt_state(tmp_path: Path) -> None:
    repo = tmp_path / "broken_repo"
    _init_dummy_git_repo(repo)
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text("{corrupt-json", encoding="utf-8")

    args = argparse.Namespace(
        repo=str(repo),
        verify_live=True,
        live_network=False,
        json=True,
        out="",
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = doctor_caps_cell.cmd_capabilities(args)

    assert rc != 0
    payload = json.loads(buf.getvalue())
    assert payload.get("config_errors")
    assert any("fractalpus.json" in err for err in payload["config_errors"])

    probe_map = {p["id"]: p for p in payload["live_probes"]["probes"]}
    assert probe_map["core.config_loader"]["status"] == "FAILED"
    assert probe_map["core.config_loader"]["failure_code"] == "CONFIG_JSON_INVALID"


def test_capabilities_verify_live_fails_strictly_on_corrupt_hooks_json(tmp_path: Path) -> None:
    repo = tmp_path / "broken_hooks_repo"
    _init_dummy_git_repo(repo)
    (repo / "hooks.json").write_text("{not-valid-json", encoding="utf-8")

    args = argparse.Namespace(
        repo=str(repo),
        verify_live=True,
        live_network=False,
        json=True,
        out="",
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = doctor_caps_cell.cmd_capabilities(args)

    assert rc != 0
    payload = json.loads(buf.getvalue())
    assert any("hooks.json" in err for err in payload.get("config_errors", []))
    probe_map = {p["id"]: p for p in payload["live_probes"]["probes"]}
    assert probe_map["canary.live_contract"]["status"] == "FAILED"
