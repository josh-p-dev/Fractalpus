"""Behavioral tests for FB-1 (#9862): shift_budgets exact-match migration,
defer_on_active_shifts default-ON, 0.0.0 stub manifest rejection,
git-tracked file mutation guard, verify-after-write native binary sync,
and full-PATH multi-Python discovery with distinct probe timeout.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from fractalpus.upgrade_cells import downstream_auto_upgrade as dau
from scripts import migrations


def test_shift_budgets_exact_match_preserves_custom_overrides() -> None:
    working = {
        "shift_budgets": {
            "red_steps": 900,
            "pcp_rotation_compactions": 1,
            "yellow_steps": 500,
            "yellow_turns": 120,
            "red_turns": 220,
            "yellow_context_pct": 0.35,
            "red_context_pct": 0.45,
        }
    }
    changes: list[str] = []
    migrations._apply_shift_budget_75_85_migration(working, changes)
    sb = working["shift_budgets"]
    # Genuine custom overrides MUST be preserved untouched (no broad <= ceiling clobbering)
    assert sb["red_steps"] == 900
    assert sb["pcp_rotation_compactions"] == 1
    assert sb["yellow_steps"] == 500
    assert sb["yellow_turns"] == 120
    assert sb["red_turns"] == 220
    assert sb["yellow_context_pct"] == 0.35
    assert sb["red_context_pct"] == 0.45

    # Exact legacy defaults still migrate cleanly
    legacy = {
        "shift_budgets": {
            "red_steps": 1050,
            "yellow_steps": 900,
            "yellow_context_pct": 0.40,
            "red_context_pct": 0.50,
            "yellow_turns": 150,
            "red_turns": 175,
        }
    }
    legacy_changes: list[str] = []
    mutated = migrations._apply_shift_budget_75_85_migration(legacy, legacy_changes)
    assert mutated is True
    lsb = legacy["shift_budgets"]
    assert lsb["red_steps"] == 4500
    assert lsb["yellow_steps"] == 3500
    assert lsb["yellow_context_pct"] == 0.75
    assert lsb["red_context_pct"] == 0.85
    assert lsb["yellow_turns"] == 600
    assert lsb["red_turns"] == 800

    # Idempotent re-run
    assert migrations._apply_shift_budget_75_85_migration(legacy, []) is False


def test_shift_budgets_pinned_opt_out_skips_migration() -> None:
    working = {
        "shift_budgets": {
            "_pinned": True,
            "red_steps": 1050,
            "yellow_context_pct": 0.32,
        },
        "topology": {
            "_pinned": True,
            "allowed_coordinator_edit_globs": [".ops/**"],
        },
    }
    changes: list[str] = []
    mutated = migrations._apply_shift_budget_75_85_migration(working, changes)
    assert mutated is False
    assert working["shift_budgets"]["red_steps"] == 1050
    assert working["shift_budgets"]["yellow_context_pct"] == 0.32
    assert "max_pcp_chars" not in working["shift_budgets"]
    assert working["topology"]["allowed_coordinator_edit_globs"] == [".ops/**"]
    assert "skipped:shift_budgets:pinned" in changes
    assert "skipped:topology:pinned" in changes

    # Per-level _pinned skips only that tier while unpinned sibling still migrates
    lvl_working = {
        "shift_budgets": {
            "by_level": {
                "L0": {"_pinned": True, "red_steps": 1050},
                "L1": {"red_steps": 1050},
            }
        }
    }
    lvl_changes: list[str] = []
    assert migrations._apply_shift_budget_75_85_migration(lvl_working, lvl_changes) is True
    assert lvl_working["shift_budgets"]["by_level"]["L0"]["red_steps"] == 1050
    assert lvl_working["shift_budgets"]["by_level"]["L1"]["red_steps"] == 4500


def test_default_defer_on_active_shifts_is_true_and_malformed_fails_closed(tmp_path: Path) -> None:
    assert dau.DEFAULT_AUTO_UPGRADE_CONFIG["defer_on_active_shifts"] is True
    user_cfg = tmp_path / "user.json"
    resolved = dau.resolve_auto_upgrade_config(tmp_path, user_config_path=user_cfg)
    assert resolved["defer_on_active_shifts"] is True

    # Malformed non-boolean value must fail closed to default True
    user_cfg.write_text(
        json.dumps({"auto_upgrade": {"enabled": True, "defer_on_active_shifts": "false"}}),
        encoding="utf-8",
    )
    resolved_bad = dau.resolve_auto_upgrade_config(tmp_path, user_config_path=user_cfg)
    assert resolved_bad["defer_on_active_shifts"] is True

    # Explicit boolean False is respected
    user_cfg.write_text(
        json.dumps({"auto_upgrade": {"enabled": True, "defer_on_active_shifts": False}}),
        encoding="utf-8",
    )
    resolved_off = dau.resolve_auto_upgrade_config(tmp_path, user_config_path=user_cfg)
    assert resolved_off["defer_on_active_shifts"] is False


def test_reject_0_0_0_stub_sha256sums_manifest_fail_closed() -> None:
    real_digest = "a" * 64
    zero_digest = "0" * 64

    # 1. Target wheel itself is 0.0.0 stub
    sha, err = dau._parse_checksum_manifest(
        f"{real_digest}  fractalpus-0.0.0-py3-none-any.whl\n",
        "fractalpus-0.0.0-py3-none-any.whl",
    )
    assert sha == ""
    assert "stub_0_0_0_manifest" in err

    # 2. Manifest contains a 0.0.0 stub entry alongside a real wheel
    sha, err = dau._parse_checksum_manifest(
        f"{real_digest}  fractalpus-6.1.0-py3-none-any.whl\n"
        f"{real_digest}  fractalpus-0.0.0-py3-none-any.whl\n",
        "fractalpus-6.1.0-py3-none-any.whl",
    )
    assert sha == ""
    assert "stub_0_0_0_manifest" in err

    # 3. All-zero digest rejected fail-closed
    sha, err = dau._parse_checksum_manifest(
        f"{zero_digest}  fractalpus-6.1.0-py3-none-any.whl\n",
        "fractalpus-6.1.0-py3-none-any.whl",
    )
    assert sha == ""
    assert "stub_zero_digest_manifest" in err

    # 4. Valid real manifest succeeds
    sha, err = dau._parse_checksum_manifest(
        f"{real_digest}  fractalpus-6.1.0-py3-none-any.whl\n",
        "fractalpus-6.1.0-py3-none-any.whl",
    )
    assert sha == real_digest
    assert err == ""


def test_git_tracked_files_not_mutated_during_auto_upgrade(tmp_path: Path) -> None:
    repo = tmp_path / "tracked_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    lock_file = ops / "fractalpus.lock.json"
    original_content = json.dumps({"installed_version": "1.0.0"}, indent=2) + "\n"
    lock_file.write_text(original_content, encoding="utf-8")

    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "add", ".ops/fractalpus.lock.json"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "track lock"], check=True, capture_output=True)

    assert dau.is_git_tracked_file(repo, lock_file) is True
    assert dau.is_git_tracked_file(repo, ops / "auto_upgrade_state.json") is False

    allowed, err = dau.guard_untracked_write_path(repo, lock_file)
    assert allowed is False
    assert "git_tracked_file_mutation_forbidden" in err

    res = dau.sync_ops_lockfile_version(repo, "2.0.0")
    assert res["ok"] is False
    assert res.get("skipped") is True
    assert lock_file.read_text(encoding="utf-8") == original_content

    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert status.stdout.strip() == ""


def test_sync_native_binary_verified_success_and_mismatch_fail_closed(tmp_path: Path) -> None:
    src = tmp_path / "src_bin"
    payload = b"FRACTALPUS-NATIVE-BINARY-PAYLOAD" * 16
    src.write_bytes(payload)
    expected_sha = hashlib.sha256(payload).hexdigest()

    dst = tmp_path / "out" / "fractalpus-native"
    res = dau.sync_native_binary_verified(src, dst, expected_sha256=expected_sha, require_executable=True)
    assert res["ok"] is True
    assert res["verified"] is True
    assert res["size_bytes"] == len(payload)
    assert res["sha256"] == expected_sha
    assert dst.read_bytes() == payload

    # Wrong expected hash fails closed and does not write target
    bad_dst = tmp_path / "out" / "fractalpus-bad"
    bad_res = dau.sync_native_binary_verified(src, bad_dst, expected_sha256="b" * 64)
    assert bad_res["ok"] is False
    assert bad_res["verified"] is False
    assert "src_sha256_mismatch" in bad_res["error"]
    assert not bad_dst.exists()

    # Empty source fails closed
    empty_src = tmp_path / "empty_bin"
    empty_src.write_bytes(b"")
    empty_res = dau.sync_native_binary_verified(empty_src, tmp_path / "out" / "empty_dst")
    assert empty_res["ok"] is False
    assert empty_res["verified"] is False
    assert "src_empty" in empty_res["error"]


def test_discover_path_pythons_full_path_and_distinct_probe_timeout(tmp_path: Path) -> None:
    assert dau.DEFAULT_PYTHON_PROBE_TIMEOUT > 0
    assert dau.DEFAULT_AUTO_UPGRADE_CONFIG["python_probe_timeout"] == dau.DEFAULT_PYTHON_PROBE_TIMEOUT

    user_cfg = tmp_path / "cfg.json"
    user_cfg.write_text(
        json.dumps({"auto_upgrade": {"python_probe_timeout": 7.5}}),
        encoding="utf-8",
    )
    assert dau.resolve_auto_upgrade_config(tmp_path, user_config_path=user_cfg)["python_probe_timeout"] == 7.5

    cur_dir = str(Path(sys.executable).resolve().parent)
    missing_dir = str(tmp_path / "does_not_exist")
    fake_dir = tmp_path / "fake_bin"
    fake_dir.mkdir()
    fake_py = fake_dir / ("python.exe" if os.name == "nt" else "python3")
    fake_py.write_text("not a real python binary", encoding="utf-8")

    env_path = os.pathsep.join([missing_dir, str(fake_dir), cur_dir])
    found = dau.discover_path_pythons(python_probe_timeout=5.0, env_path=env_path, include_current=True)
    assert len(found) >= 1
    cur_norm = os.path.normcase(os.path.normpath(str(Path(sys.executable).resolve())))
    assert any(
        os.path.normcase(os.path.normpath(str(Path(item["resolved_path"]).resolve()))) == cur_norm
        and item["ok"] is True
        and bool(item["version"])
        for item in found
    )
