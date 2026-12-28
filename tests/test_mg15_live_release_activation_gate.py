"""Behavioral tests for MG15 Live-Release Activation & Zero-Stale-Version Gate.

Covers all frozen contracts from ``plan.md``:
1. Out-of-CWD ``-I`` ``importlib.metadata`` interpreter probing
2. Atomic dual-location activation receipts
3. Monotonic anti-downgrade guard on a real temp git repo
4. Resilient shadow eviction including simulated Windows ``[WinError 32]``
5. Local-main full sync & ``~/.local/bin`` native binary atomic copy
6. SemVer 2.0.0 ordering & real git release tag discovery
7. Live native binary SHA-256 + ``version --json`` verification
8. Exact-PID stale MCP server recycling
9. Fail-closed ``verify_live_release`` gate across all failure modes
10. CLI discovery & parser integration (``upgrade``, ``verify-live-release``)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands
from fractalpus.release_activation_gate import (
    compare_semver,
    find_and_recycle_stale_mcp_pids,
    latest_local_git_release_tag,
    main as gate_main,
    verify_live_release,
    verify_native_binary_live,
)
from fractalpus.upgrade_cells import (
    PLUGIN_RECEIPT_NAME,
    REPO_RECEIPT_REL_PATH,
    SCHEMA_VERSION,
    build_activation_receipt,
    compute_file_sha256,
    default_user_local_bin_native_path,
    evaluate_monotonic_guard,
    evict_shadow_plugin_dirs_resilient,
    is_strict_ancestor,
    is_transient_lock_error,
    probe_python_site_packages_version,
    read_activation_receipt,
    run_local_main_with_full_sync,
    sync_native_binary_to_local_bin,
    write_activation_receipts,
)

REQUIRED_RECEIPT_KEYS = frozenset(
    {
        "schema_version",
        "activated_version",
        "activated_commit_sha",
        "3x_python_site_packages",
        "plugin_json_version",
        "native_binary_sha256",
        "recycled_mcp_pids",
        "activated_utc",
        "source",
    }
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "mg15-test@example.invalid")
    _git(repo, "config", "user.name", "MG15 Test")
    _git(repo, "config", "commit.gpgsign", "false")


def _mark_self_repo(repo: Path) -> None:
    """Create minimal self-repo markers so ``is_self_repo(repo)`` returns True.

    Keeps self-repo monotonic-guard tests isolated from the downstream semver
    check against the live installed ``fractalpus`` version.
    """
    local_upgrade = repo / "fractalpus" / "local_self_upgrade.py"
    local_upgrade.parent.mkdir(parents=True, exist_ok=True)
    local_upgrade.write_text("# test self-repo marker\n", encoding="utf-8")
    (repo / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "4.1.0"}),
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "4.1.0"\n',
        encoding="utf-8",
    )


def _commit_file(repo: Path, rel_path: str, content: str, message: str) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _native_bin_name() -> str:
    return "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"


def _make_winerror_32(msg: str = "The process cannot access the file") -> PermissionError:
    if os.name == "nt":
        return PermissionError(13, msg, None, 32)

    class _WinError32(PermissionError):
        winerror = 32

    return _WinError32(13, msg)


def _write_plugin_manifest(plugins_dir: Path, version: str) -> Path:
    plugin_dir = plugins_dir / "fractalpus"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    manifest = plugin_dir / "plugin.json"
    manifest.write_text(json.dumps({"name": "fractalpus", "version": version}), encoding="utf-8")
    return plugin_dir


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ok_python_prober(version: str = "4.1.0", *, is_site_packages: bool = True) -> Any:
    def _probe(exe: str | Path) -> dict[str, Any]:
        loc = (
            "/fake/site-packages/fractalpus/__init__.py"
            if is_site_packages
            else "/fake/repo/fractalpus/__init__.py"
        )
        return {
            "interpreter": str(exe),
            "ok": True,
            "version": version,
            "package_location": loc,
            "is_site_packages": is_site_packages,
            "error": "",
        }

    return _probe


def _ok_native_runner(version: str = "4.1.0") -> Any:
    def _run(cmd: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps({"version": version, "ok": True}),
            stderr="",
        )

    return _run


def _make_valid_env(tmp_path: Path, *, version: str = "4.1.0", activated_utc: str = "2026-06-01T12:00:00Z") -> dict[str, Any]:
    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _init_git_repo(repo)
    sha = _commit_file(repo, "README.md", f"release {version}\n", f"release v{version}")
    _git(repo, "tag", f"v{version}")

    plugin_dir = _write_plugin_manifest(plugins_dir, version)
    shadow = plugins_dir / ".fractalpus.prev_known_good"
    shadow.mkdir(parents=True, exist_ok=True)
    (shadow / "stale.txt").write_text("old", encoding="utf-8")

    native_path = default_user_local_bin_native_path(home_dir=home_dir)
    native_path.parent.mkdir(parents=True, exist_ok=True)
    native_bytes = f"fake-native-binary-{version}".encode("utf-8")
    native_path.write_bytes(native_bytes)
    native_sha = _sha256_bytes(native_bytes)

    receipt = build_activation_receipt(
        activated_version=version,
        activated_commit_sha=sha,
        python_site_packages={
            sys.executable: {
                "interpreter": sys.executable,
                "ok": True,
                "version": version,
                "package_location": "/fake/site-packages/fractalpus/__init__.py",
                "is_site_packages": True,
                "error": "",
            }
        },
        plugin_json_version=version,
        native_binary_sha256=native_sha,
        recycled_mcp_pids=[],
        activated_utc=activated_utc,
        source="test_fixture",
    )
    write_activation_receipts(receipt, repo_root=repo, plugins_dir=plugins_dir)
    return {
        "repo": repo,
        "plugins_dir": plugins_dir,
        "plugin_dir": plugin_dir,
        "shadow": shadow,
        "home_dir": home_dir,
        "native_path": native_path,
        "native_sha": native_sha,
        "sha": sha,
        "activated_utc": activated_utc,
        "version": version,
    }


# ---------------------------------------------------------------------------
# 1. Out-of-CWD -I importlib.metadata probe
# ---------------------------------------------------------------------------


def test_probe_python_site_packages_ignores_repo_cwd_shadow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_repo = tmp_path / "shadow_repo"
    shadow_pkg = fake_repo / "fractalpus"
    shadow_pkg.mkdir(parents=True)
    (shadow_pkg / "__init__.py").write_text('__version__ = "99.99.99"\n', encoding="utf-8")

    shadow_dist = fake_repo / "fractalpus-99.99.99.dist-info"
    shadow_dist.mkdir(parents=True)
    (shadow_dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: fractalpus\nVersion: 99.99.99\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(fake_repo)
    res = probe_python_site_packages_version(sys.executable)

    assert set(res.keys()) >= {
        "interpreter",
        "ok",
        "version",
        "package_location",
        "is_site_packages",
        "error",
    }
    assert res["version"] != "99.99.99"
    assert "99.99.99" not in res["package_location"]
    if res["package_location"]:
        loc_resolved = Path(res["package_location"]).resolve()
        assert fake_repo.resolve() not in loc_resolved.parents
        assert loc_resolved != fake_repo.resolve()


def test_probe_python_site_packages_missing_interpreter_fails(tmp_path: Path) -> None:
    missing = tmp_path / "nonexistent_python_interpreter_xyz.exe"
    res = probe_python_site_packages_version(missing)

    assert res["ok"] is False
    assert res["version"] == ""
    assert res["is_site_packages"] is False
    assert res["error"]


# ---------------------------------------------------------------------------
# 2. Activation receipts
# ---------------------------------------------------------------------------


def test_activation_receipt_required_keys_and_atomic_dual_write(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    repo.mkdir()
    (plugins_dir / "fractalpus").mkdir(parents=True)

    py_map = {
        sys.executable: {
            "interpreter": sys.executable,
            "ok": True,
            "version": "4.1.0",
            "package_location": "/fake/site-packages/fractalpus/__init__.py",
            "is_site_packages": True,
            "error": "",
        }
    }
    receipt = build_activation_receipt(
        activated_version="4.1.0",
        activated_commit_sha="a" * 40,
        python_site_packages=py_map,
        plugin_json_version="4.1.0",
        native_binary_sha256="b" * 64,
        recycled_mcp_pids=[12345],
        source="upgrade",
    )

    assert REQUIRED_RECEIPT_KEYS <= set(receipt.keys())
    assert receipt["schema_version"] == SCHEMA_VERSION
    assert receipt["activated_version"] == "4.1.0"
    assert receipt["activated_commit_sha"] == "a" * 40
    assert receipt["3x_python_site_packages"] == py_map
    assert receipt["plugin_json_version"] == "4.1.0"
    assert receipt["native_binary_sha256"] == "b" * 64
    assert receipt["recycled_mcp_pids"] == [12345]
    assert receipt["activated_utc"]
    assert receipt["source"] == "upgrade"

    written = write_activation_receipts(receipt, repo_root=repo, plugins_dir=plugins_dir)
    repo_receipt_path = repo / REPO_RECEIPT_REL_PATH
    plugin_receipt_path = plugins_dir / "fractalpus" / PLUGIN_RECEIPT_NAME

    assert repo_receipt_path.is_file()
    assert plugin_receipt_path.is_file()
    assert set(written.values()) >= {str(repo_receipt_path), str(plugin_receipt_path)}

    assert json.loads(repo_receipt_path.read_text(encoding="utf-8")) == receipt
    assert json.loads(plugin_receipt_path.read_text(encoding="utf-8")) == receipt

    # No stray temp files left behind by atomic writes
    assert [p.name for p in repo_receipt_path.parent.iterdir() if p.name.endswith(".tmp")] == []
    assert [p.name for p in plugin_receipt_path.parent.iterdir() if p.name.endswith(".tmp")] == []

    # Reads back accurately from either location independently
    assert read_activation_receipt(repo_root=repo) == receipt
    assert read_activation_receipt(plugins_dir=plugins_dir) == receipt
    assert read_activation_receipt(repo_root=tmp_path / "empty_a", plugins_dir=tmp_path / "empty_b") is None


# ---------------------------------------------------------------------------
# 3. Monotonic anti-downgrade guard on real temp git repo
# ---------------------------------------------------------------------------


def test_monotonic_guard_blocks_strict_ancestor_and_allows_exact_tag_override(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    _init_git_repo(repo)
    _write_plugin_manifest(plugins_dir, "4.1.0")

    sha_a = _commit_file(repo, "app.py", "VERSION = '4.1.0'\n", "commit A v4.1.0")
    _git(repo, "tag", "v4.1.0")
    sha_b = _commit_file(repo, "app.py", "VERSION = '4.1.1-dev'\n", "commit B newer main")
    sha_c = _commit_file(repo, "future.py", "x = 1\n", "commit C forward")
    # Reset HEAD back to B so B is active and C is strictly ahead
    _git(repo, "reset", "--hard", sha_b)

    receipt = build_activation_receipt(
        activated_version="4.1.1-dev",
        activated_commit_sha=sha_b,
        python_site_packages={},
        plugin_json_version="4.1.0",
        native_binary_sha256="",
        recycled_mcp_pids=[],
        activated_utc="2026-06-01T12:00:00Z",
        source="local_main",
    )
    write_activation_receipts(receipt, repo_root=repo, plugins_dir=plugins_dir)

    assert is_strict_ancestor(repo, sha_a, sha_b) is True
    assert is_strict_ancestor(repo, sha_b, sha_a) is False
    assert is_strict_ancestor(repo, sha_b, sha_b) is False
    assert is_strict_ancestor(repo, "not-a-sha", sha_b) is False

    blocked = evaluate_monotonic_guard(
        repo_root=repo,
        plugins_dir=plugins_dir,
        target_commit_sha=sha_a,
        target_ref="v4.1.0",
        exact_tag=False,
    )
    assert blocked["allow_github_overwrite"] is False
    assert blocked["is_strict_ancestor_downgrade"] is True
    assert blocked["exact_tag"] is False
    assert blocked["recommended_action"] == "chain_local_main"
    assert blocked["activated_commit_sha"] == sha_b
    assert blocked["target_commit_sha"] == sha_a

    override = evaluate_monotonic_guard(
        repo_root=repo,
        plugins_dir=plugins_dir,
        target_commit_sha=sha_a,
        target_ref="v4.1.0",
        exact_tag=True,
    )
    assert override["allow_github_overwrite"] is True
    assert override["is_strict_ancestor_downgrade"] is True
    assert override["exact_tag"] is True
    assert override["recommended_action"] == "exact_tag_override"

    forward = evaluate_monotonic_guard(
        repo_root=repo,
        plugins_dir=plugins_dir,
        target_commit_sha=sha_c,
        target_ref="main",
        exact_tag=False,
    )
    assert forward["allow_github_overwrite"] is True
    assert forward["is_strict_ancestor_downgrade"] is False
    assert forward["recommended_action"] == "proceed_github"


# ---------------------------------------------------------------------------
# 4. Resilient shadow eviction (normal + WinError 32)
# ---------------------------------------------------------------------------


def test_evict_shadow_plugin_dirs_normal(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    shadow = plugins_dir / ".fractalpus.prev_known_good"
    shadow.mkdir(parents=True)
    (shadow / "plugin.json").write_text("{}", encoding="utf-8")

    res = evict_shadow_plugin_dirs_resilient(plugins_dir)

    assert res["ok"] is True
    assert res["degraded"] is False
    assert len(res["evicted"]) >= 1
    assert res["deferred"] == []
    assert not shadow.exists()


def test_evict_shadow_plugin_dirs_winerror_32_degrades_gracefully(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    shadow = plugins_dir / ".fractalpus.prev_known_good"
    shadow.mkdir(parents=True)
    (shadow / "locked.pyd").write_bytes(b"dll")
    retry_queue = tmp_path / "retry_queue.json"

    win32_exc = _make_winerror_32()
    assert is_transient_lock_error(win32_exc) is True

    attempts = 0

    def _always_locked(src: Path, dst: Path) -> None:
        nonlocal attempts
        attempts += 1
        raise win32_exc

    res = evict_shadow_plugin_dirs_resilient(
        plugins_dir,
        max_attempts=3,
        retry_delay_s=0.0,
        retry_queue_path=retry_queue,
        move_fn=_always_locked,
    )

    assert attempts == 3
    assert res["ok"] is True
    assert res["degraded"] is True
    assert len(res["deferred"]) == 1
    assert ".fractalpus.prev_known_good" in json.dumps(res["deferred"][0])
    assert res["retry_queue_path"] == str(retry_queue)
    assert retry_queue.is_file()
    queued = json.loads(retry_queue.read_text(encoding="utf-8"))
    assert ".fractalpus.prev_known_good" in json.dumps(queued)


def test_evict_shadow_plugin_dirs_retries_then_succeeds(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    shadow = plugins_dir / ".fractalpus.prev_known_good"
    shadow.mkdir(parents=True)
    (shadow / "f.txt").write_text("ok", encoding="utf-8")

    attempts = 0

    def _flaky_move(src: Path, dst: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _make_winerror_32()
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)

    res = evict_shadow_plugin_dirs_resilient(
        plugins_dir,
        max_attempts=3,
        retry_delay_s=0.0,
        move_fn=_flaky_move,
    )

    assert attempts == 2
    assert res["ok"] is True
    assert res["degraded"] is False
    assert len(res["evicted"]) == 1
    assert res["deferred"] == []
    assert not shadow.exists()


# ---------------------------------------------------------------------------
# 5. Local-main full sync & ~/.local/bin native binary copy
# ---------------------------------------------------------------------------


def test_default_user_local_bin_native_path_and_atomic_sync(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    expected_dest = home_dir / ".local" / "bin" / _native_bin_name()
    assert default_user_local_bin_native_path(home_dir=home_dir) == expected_dest

    src = tmp_path / "build" / _native_bin_name()
    src.parent.mkdir(parents=True)
    payload_v1 = b"native-binary-v1-content"
    src.write_bytes(payload_v1)

    res1 = sync_native_binary_to_local_bin(src, home_dir=home_dir)
    assert res1["ok"] is True
    assert Path(res1["destination"]) == expected_dest
    assert expected_dest.read_bytes() == payload_v1
    assert res1["sha256"] == compute_file_sha256(expected_dest) == _sha256_bytes(payload_v1)

    # Atomic overwrite replaces content cleanly
    payload_v2 = b"native-binary-v2-updated-bytes"
    src.write_bytes(payload_v2)
    res2 = sync_native_binary_to_local_bin(src, home_dir=home_dir)
    assert res2["ok"] is True
    assert expected_dest.read_bytes() == payload_v2
    assert res2["sha256"] == compute_file_sha256(expected_dest) == _sha256_bytes(payload_v2)

    missing = sync_native_binary_to_local_bin(tmp_path / "missing.bin", home_dir=home_dir)
    assert missing["ok"] is False
    assert missing["error"]


def test_run_local_main_with_full_sync_evicts_syncs_and_writes_receipts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _init_git_repo(repo)
    sha = _commit_file(repo, "pyproject.toml", '[project]\nversion = "4.1.0"\n', "v4.1.0")
    _git(repo, "tag", "v4.1.0")

    _write_plugin_manifest(plugins_dir, "4.1.0")
    shadow = plugins_dir / ".fractalpus.prev_known_good"
    shadow.mkdir(parents=True)
    (shadow / "stale.txt").write_text("stale", encoding="utf-8")

    # Place a fake freshly built native binary in standard cargo release output path
    built_native = repo / "fractalpus-native" / "target" / "release" / _native_bin_name()
    built_native.parent.mkdir(parents=True)
    built_bytes = b"freshly-built-native-4.1.0"
    built_native.write_bytes(built_bytes)

    runner_calls: list[argparse.Namespace] = []

    def _fake_upgrade_runner(ns: argparse.Namespace) -> int:
        runner_calls.append(ns)
        return 0

    args = argparse.Namespace(
        local_main=True,
        repo=str(repo),
        repo_root=str(repo),
        plugins_dir=str(plugins_dir),
        skip_native=False,
        rebuild_native=False,
        json=True,
    )
    res = run_local_main_with_full_sync(
        args,
        upgrade_runner=_fake_upgrade_runner,
        repo_root=repo,
        plugins_dir=plugins_dir,
        home_dir=home_dir,
        python_prober=_ok_python_prober("4.1.0"),
    )

    assert res["ok"] is True
    assert len(runner_calls) == 1
    assert not shadow.exists()

    dest_native = default_user_local_bin_native_path(home_dir=home_dir)
    assert dest_native.is_file()
    assert dest_native.read_bytes() == built_bytes

    repo_receipt = read_activation_receipt(repo_root=repo)
    plugin_receipt = read_activation_receipt(plugins_dir=plugins_dir)
    assert repo_receipt is not None
    assert plugin_receipt is not None
    assert set(repo_receipt.keys()) >= REQUIRED_RECEIPT_KEYS
    assert repo_receipt["native_binary_sha256"] == _sha256_bytes(built_bytes)
    assert repo_receipt["activated_commit_sha"] == sha
    assert repo_receipt["plugin_json_version"] == "4.1.0"
    assert plugin_receipt["native_binary_sha256"] == _sha256_bytes(built_bytes)


# ---------------------------------------------------------------------------
# 6. SemVer & git release tag discovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("v4.1.0", "4.1.0", 0),
        ("V4.1.0", "4.1.0", 0),
        ("4.1.0+build.1", "4.1.0+build.2", 0),
        ("4.1.0-alpha.1", "4.1.0-alpha.2", -1),
        ("4.1.0-alpha.2", "4.1.0-alpha.10", -1),
        ("4.1.0-alpha.1", "4.1.0-alpha.beta", -1),
        ("4.1.0-alpha", "4.1.0-beta", -1),
        ("4.1.0-rc.1", "4.1.0", -1),
        ("4.1.0", "4.1.0-rc.1", 1),
        ("4.2.0", "4.1.9", 1),
        ("5.0.0", "4.99.99", 1),
    ],
)
def test_compare_semver_ordering(a: str, b: str, expected: int) -> None:
    assert compare_semver(a, b) == expected


@pytest.mark.parametrize("bad", ["", "not-a-version", "4.1", "v4.1.x", "4.1.0.0"])
def test_compare_semver_invalid_raises(bad: str) -> None:
    with pytest.raises(ValueError):
        compare_semver(bad, "4.1.0")


def test_latest_local_git_release_tag_real_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _commit_file(repo, "f.txt", "1\n", "c1")
    for tag in ("v3.9.0", "v4.1.0-rc.1", "v4.1.0", "non-semver-tag", "release-foo"):
        _git(repo, "tag", tag)

    assert latest_local_git_release_tag(repo) == "v4.1.0"

    empty_repo = tmp_path / "empty_tags"
    _init_git_repo(empty_repo)
    _commit_file(empty_repo, "f.txt", "1\n", "c1")
    _git(empty_repo, "tag", "not-semver")
    assert latest_local_git_release_tag(empty_repo) == ""

    def _failing_git(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["git"], returncode=128, stdout="", stderr="fatal")

    assert latest_local_git_release_tag(repo, git_runner=_failing_git) == ""


# ---------------------------------------------------------------------------
# 7. Native binary live verification
# ---------------------------------------------------------------------------


def test_verify_native_binary_live_cases(tmp_path: Path) -> None:
    bin_path = tmp_path / _native_bin_name()
    content = b"fake-native-bin"
    bin_path.write_bytes(content)
    good_sha = _sha256_bytes(content)

    passed = verify_native_binary_live(
        bin_path,
        expected_sha256=good_sha.upper(),
        runner=_ok_native_runner("4.1.0"),
    )
    assert passed["ok"] is True
    assert passed["exists"] is True
    assert passed["sha256_match"] is True
    assert passed["sha256"] == good_sha
    assert passed["version"] == "4.1.0"

    missing = verify_native_binary_live(tmp_path / "absent.bin", runner=_ok_native_runner("4.1.0"))
    assert missing["ok"] is False
    assert missing["exists"] is False

    bad_sha = verify_native_binary_live(
        bin_path,
        expected_sha256="0" * 64,
        runner=_ok_native_runner("4.1.0"),
    )
    assert bad_sha["ok"] is False
    assert bad_sha["sha256_match"] is False

    nonzero = verify_native_binary_live(
        bin_path,
        expected_sha256=good_sha,
        runner=lambda cmd, timeout=10.0: subprocess.CompletedProcess(cmd, 2, "", "boom"),
    )
    assert nonzero["ok"] is False
    assert nonzero["returncode"] == 2

    invalid_json = verify_native_binary_live(
        bin_path,
        expected_sha256=good_sha,
        runner=lambda cmd, timeout=10.0: subprocess.CompletedProcess(cmd, 0, "not-json{", ""),
    )
    assert invalid_json["ok"] is False

    non_dict_json = verify_native_binary_live(
        bin_path,
        expected_sha256=good_sha,
        runner=lambda cmd, timeout=10.0: subprocess.CompletedProcess(cmd, 0, "[1, 2, 3]", ""),
    )
    assert non_dict_json["ok"] is False


# ---------------------------------------------------------------------------
# 8. Stale MCP PID recycling
# ---------------------------------------------------------------------------


def test_find_and_recycle_stale_mcp_pids_behavior() -> None:
    activated = "2026-06-01T12:00:00Z"
    procs = [
        {
            "pid": 41001,
            "started_utc": "2026-06-01T11:30:00Z",
            "cmdline": "python -m fractalpus mcp serve --stdio",
        },
        {
            "pid": 41002,
            "started_utc": "2026-06-01T12:05:00Z",
            "cmdline": "python -m fractalpus mcp serve --stdio",
        },
        {
            "pid": 41003,
            "started_utc": "2026-06-01T10:00:00Z",
            "cmdline": "python -m http.server 8000",
        },
        {
            "pid": os.getpid(),
            "started_utc": "2026-06-01T10:00:00Z",
            "cmdline": "fractalpus mcp serve",
        },
    ]

    alive = list(procs)
    killed: list[int] = []

    def _kill_and_remove(pid: int) -> bool:
        killed.append(pid)
        alive[:] = [p for p in alive if p["pid"] != pid]
        return True

    res_auto = find_and_recycle_stale_mcp_pids(
        activated,
        auto_recycle=True,
        process_lister=lambda: list(alive),
        process_killer=_kill_and_remove,
        verify_delay_s=0.0,
    )
    assert killed == [41001]
    assert res_auto["ok"] is True
    assert res_auto["recycled_pids"] == [41001]
    assert res_auto["failed_pids"] == []
    assert res_auto["remaining_stale_pids"] == []

    killed_no_auto: list[int] = []
    res_no_auto = find_and_recycle_stale_mcp_pids(
        activated,
        auto_recycle=False,
        process_lister=lambda: procs,
        process_killer=lambda pid: (killed_no_auto.append(pid) or True),
    )
    assert killed_no_auto == []
    assert res_no_auto["ok"] is False
    assert res_no_auto["stale_pids"] == [41001]
    assert res_no_auto["remaining_stale_pids"] == [41001]

    res_fail_kill = find_and_recycle_stale_mcp_pids(
        activated,
        auto_recycle=True,
        process_lister=lambda: procs,
        process_killer=lambda _pid: False,
    )
    assert res_fail_kill["ok"] is False
    assert res_fail_kill["failed_pids"] == [41001]
    assert res_fail_kill["remaining_stale_pids"] == [41001]

    bad_ts = find_and_recycle_stale_mcp_pids("", process_lister=lambda: procs)
    assert bad_ts["ok"] is False
    assert bad_ts["error"]


# ---------------------------------------------------------------------------
# 9. Fail-closed verify_live_release
# ---------------------------------------------------------------------------


def test_verify_live_release_passes_even_with_shadow_dir_present(tmp_path: Path) -> None:
    env = _make_valid_env(tmp_path)
    assert env["shadow"].is_dir()

    res = verify_live_release(
        repo_root=env["repo"],
        plugins_dir=env["plugins_dir"],
        home_dir=env["home_dir"],
        python_prober=_ok_python_prober("4.1.0"),
        native_runner=_ok_native_runner("4.1.0"),
        process_lister=lambda: [],
        process_killer=lambda _pid: True,
    )
    assert res["ok"] is True
    assert res["errors"] == []
    assert res["latest_release_tag"] == "v4.1.0"
    assert res["receipt_found"] is True
    assert not env["shadow"].exists()


def test_verify_live_release_fails_on_stale_python_version(tmp_path: Path) -> None:
    env = _make_valid_env(tmp_path)
    res = verify_live_release(
        repo_root=env["repo"],
        plugins_dir=env["plugins_dir"],
        home_dir=env["home_dir"],
        python_prober=_ok_python_prober("4.0.9"),
        native_runner=_ok_native_runner("4.1.0"),
        process_lister=lambda: [],
    )
    assert res["ok"] is False
    assert res["errors"]


def test_verify_live_release_fails_on_shadowed_non_site_packages_python(tmp_path: Path) -> None:
    env = _make_valid_env(tmp_path)
    res = verify_live_release(
        repo_root=env["repo"],
        plugins_dir=env["plugins_dir"],
        home_dir=env["home_dir"],
        python_prober=_ok_python_prober("4.1.0", is_site_packages=False),
        native_runner=_ok_native_runner("4.1.0"),
        process_lister=lambda: [],
    )
    assert res["ok"] is False
    assert res["errors"]


def test_verify_live_release_fails_on_stale_plugin_json(tmp_path: Path) -> None:
    env = _make_valid_env(tmp_path)
    _write_plugin_manifest(env["plugins_dir"], "4.0.9")
    res = verify_live_release(
        repo_root=env["repo"],
        plugins_dir=env["plugins_dir"],
        home_dir=env["home_dir"],
        python_prober=_ok_python_prober("4.1.0"),
        native_runner=_ok_native_runner("4.1.0"),
        process_lister=lambda: [],
    )
    assert res["ok"] is False
    assert res["errors"]


def test_verify_live_release_fails_on_native_missing_mismatch_and_runner_error(
    tmp_path: Path,
) -> None:
    # Missing native binary
    env_missing = _make_valid_env(tmp_path / "missing")
    env_missing["native_path"].unlink()
    r1 = verify_live_release(
        repo_root=env_missing["repo"],
        plugins_dir=env_missing["plugins_dir"],
        home_dir=env_missing["home_dir"],
        python_prober=_ok_python_prober("4.1.0"),
        native_runner=_ok_native_runner("4.1.0"),
        process_lister=lambda: [],
    )
    assert r1["ok"] is False

    # SHA-256 mismatch
    env_mismatch = _make_valid_env(tmp_path / "mismatch")
    env_mismatch["native_path"].write_bytes(b"tampered-bytes")
    r2 = verify_live_release(
        repo_root=env_mismatch["repo"],
        plugins_dir=env_mismatch["plugins_dir"],
        home_dir=env_mismatch["home_dir"],
        python_prober=_ok_python_prober("4.1.0"),
        native_runner=_ok_native_runner("4.1.0"),
        process_lister=lambda: [],
    )
    assert r2["ok"] is False

    # Native runner failure
    env_fail = _make_valid_env(tmp_path / "runner_fail")
    r3 = verify_live_release(
        repo_root=env_fail["repo"],
        plugins_dir=env_fail["plugins_dir"],
        home_dir=env_fail["home_dir"],
        python_prober=_ok_python_prober("4.1.0"),
        native_runner=lambda cmd, timeout=10.0: subprocess.CompletedProcess(cmd, 1, "", "err"),
        process_lister=lambda: [],
    )
    assert r3["ok"] is False


def test_verify_live_release_stale_mcp_auto_recycle_and_no_recycle_fail(tmp_path: Path) -> None:
    env = _make_valid_env(tmp_path, activated_utc="2026-06-01T12:00:00Z")
    stale_procs = [
        {
            "pid": 55001,
            "started_utc": "2026-06-01T11:00:00Z",
            "cmdline": "fractalpus mcp serve --stdio",
        }
    ]

    r_no_recycle = verify_live_release(
        repo_root=env["repo"],
        plugins_dir=env["plugins_dir"],
        home_dir=env["home_dir"],
        auto_recycle_stale_mcp=False,
        python_prober=_ok_python_prober("4.1.0"),
        native_runner=_ok_native_runner("4.1.0"),
        process_lister=lambda: stale_procs,
        process_killer=lambda _pid: True,
    )
    assert r_no_recycle["ok"] is False

    alive = list(stale_procs)
    killed: list[int] = []

    def _kill_and_remove(pid: int) -> bool:
        killed.append(pid)
        alive[:] = [p for p in alive if p["pid"] != pid]
        return True

    r_recycle = verify_live_release(
        repo_root=env["repo"],
        plugins_dir=env["plugins_dir"],
        home_dir=env["home_dir"],
        auto_recycle_stale_mcp=True,
        python_prober=_ok_python_prober("4.1.0"),
        native_runner=_ok_native_runner("4.1.0"),
        process_lister=lambda: list(alive),
        process_killer=_kill_and_remove,
    )
    assert r_recycle["ok"] is True
    assert killed == [55001]
    assert r_recycle["checks"]["mcp_processes"]["recycled_pids"] == [55001]


# ---------------------------------------------------------------------------
# 10. CLI integration
# ---------------------------------------------------------------------------


def test_cli_discovers_upgrade_and_verify_live_release_with_new_flags() -> None:
    specs = discover_commands(reload=True)
    assert "upgrade" in specs
    assert "verify-live-release" in specs

    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    assert specs["upgrade"].register_parser is not None
    specs["upgrade"].register_parser(sub)

    ns = parser.parse_args(["upgrade", "--exact-tag", "--verify-live-release"])
    assert ns.exact_tag is True
    assert ns.verify_live_release is True


def test_gate_main_returns_nonzero_json_on_stale_env(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _make_valid_env(tmp_path)
    _write_plugin_manifest(env["plugins_dir"], "4.0.9")

    rc = gate_main(
        [
            "--repo",
            str(env["repo"]),
            "--plugins-dir",
            str(env["plugins_dir"]),
            "--home-dir",
            str(env["home_dir"]),
            "--json",
        ]
    )
    captured = capsys.readouterr()
    assert rc != 0
    payload = json.loads(captured.out)
    assert isinstance(payload, dict)
    assert payload["ok"] is False


def _parse_upgrade_args(
    argv: list[str],
    *,
    home_dir: Path | None = None,
    no_smartscripts: bool = True,
) -> argparse.Namespace:
    """Parse ``fractalpus upgrade`` argv using the real command parser."""
    from fractalpus.commands import upgrade_cmd

    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command", required=True)
    upgrade_cmd.register_parser(sub)
    ns = parser.parse_args(["upgrade", *argv])
    if home_dir is not None:
        ns.home_dir = str(home_dir)
    if no_smartscripts:
        ns.no_smartscripts = True
    return ns


def _install_real_cli_io_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    home_dir: Path | None = None,
    commit_sha: Any = None,
    latest_tag: str | None = None,
    forbid_network: bool = False,
    forbid_pip: bool = False,
    doctor_ok: bool = True,
    pip_returncode: int = 0,
    pip_stderr: str = "",
) -> dict[str, Any]:
    """Bind real ``scripts.fractalpus_cli`` and patch only true OS/network/subprocess edges.

    Guarantees hermeticity:
    - Never touches user ``~/.local/bin``, ``~/.gemini``, site-packages debris, or global lock.
    - Intercepts ``urllib.request.urlopen``, ``pip install``, ``doctor`` subprocess, and
      ``git ls-remote`` while letting local ``git`` commands and all real CLI upgrade logic run.
    """
    import importlib
    import importlib.util
    import io
    import types
    import urllib.error
    import urllib.parse
    import urllib.request

    import fractalpus.commands._shared as cmd_shared
    import fractalpus.commands.cli_cells._shared as cell_shared

    repo_root = Path(__file__).resolve().parents[1]
    scripts_dir = repo_root / "scripts"

    def _load_real_script(mod_name: str, filename: str) -> Any:
        try:
            mod = importlib.import_module(f"scripts.{mod_name}")
            mod_file = getattr(mod, "__file__", None)
            if mod_file and Path(mod_file).resolve() == (scripts_dir / filename).resolve():
                return mod
        except ModuleNotFoundError:
            pass
        if mod_name in sys.modules:
            existing = sys.modules[mod_name]
            mod_file = getattr(existing, "__file__", None)
            if mod_file and Path(mod_file).resolve() == (scripts_dir / filename).resolve():
                return existing
        script_path = scripts_dir / filename
        key = f"_mg15_real_{mod_name}"
        existing_key = sys.modules.get(key)
        if existing_key is not None:
            return existing_key
        spec = importlib.util.spec_from_file_location(key, str(script_path))
        assert spec is not None and spec.loader is not None, f"Could not load {script_path}"
        mod = importlib.util.module_from_spec(spec)
        sys.modules[key] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(key, None)
            raise
        return mod

    real_cli = _load_real_script("fractalpus_cli", "fractalpus_cli.py")
    upgrade_lock = _load_real_script("upgrade_lock", "upgrade_lock.py")

    resolved_home = home_dir if home_dir is not None else tmp_path / "home"
    resolved_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(resolved_home))
    monkeypatch.setenv("USERPROFILE", str(resolved_home))

    # Provide an isolated hermetic plugin_root under tmp_path so plugin refresh
    # and activation receipts can never link to or write into the live worktree.
    isolated_plugin_root = tmp_path / "plugin_root"
    isolated_plugin_root.mkdir(parents=True, exist_ok=True)
    (isolated_plugin_root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "4.1.0"}),
        encoding="utf-8",
    )
    src_cfg = repo_root / "fractalpus.config.json"
    if src_cfg.is_file():
        (isolated_plugin_root / "fractalpus.config.json").write_text(
            src_cfg.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    else:
        (isolated_plugin_root / "fractalpus.config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_ROOT", str(isolated_plugin_root))
    monkeypatch.setenv("PLUGIN_ROOT", str(isolated_plugin_root))
    monkeypatch.setattr(real_cli, "find_plugin_root", lambda: isolated_plugin_root, raising=False)
    monkeypatch.chdir(tmp_path)

    # Route upgrade lock and debris cleanup away from host temp/site-packages.
    lock_file = tmp_path / "fractalpus-upgrade.lock"
    for ul_key in ("scripts.upgrade_lock", "upgrade_lock"):
        ul_mod = sys.modules.get(ul_key)
        if ul_mod is not None:
            monkeypatch.setattr(ul_mod, "default_upgrade_lock_path", lambda: lock_file)
            monkeypatch.setattr(ul_mod, "cleanup_pip_debris", lambda *_a, **_kw: [])
    monkeypatch.setattr(upgrade_lock, "default_upgrade_lock_path", lambda: lock_file)
    monkeypatch.setattr(upgrade_lock, "cleanup_pip_debris", lambda *_a, **_kw: [])
    monkeypatch.setitem(sys.modules, "upgrade_lock", upgrade_lock)
    monkeypatch.setitem(sys.modules, "scripts.upgrade_lock", upgrade_lock)

    # Avoid repeating the ~42s isolated hook-canary subprocess on every staging swap
    # (dedicated canary tests cover hook isolation; verified passing on this worktree).
    import fractalpus.hook_isolation_canary as hook_canary

    monkeypatch.setattr(
        hook_canary,
        "run_hook_isolation_canary",
        lambda _path, isolated=True: {"ok": True, "isolated": bool(isolated), "probes": []},
    )

    # Ensure both command registries resolve the real CLI facade module via public API.
    cmd_shared.set_cli_module(real_cli)
    cell_shared.set_cli_module(real_cli)

    urlopen_calls: list[str] = []
    pip_calls: list[list[str]] = []
    doctor_calls: list[list[str]] = []

    class _JsonHttpResp(io.BytesIO):
        def __init__(self, payload: dict[str, Any]) -> None:
            super().__init__(json.dumps(payload).encode("utf-8"))

        def __enter__(self) -> _JsonHttpResp:
            return self

        def __exit__(self, *_exc: Any) -> bool:
            return False

    def _edge_urlopen(req: Any, timeout: float = 10.0) -> Any:
        _ = timeout
        url = req.full_url if hasattr(req, "full_url") else str(req)
        urlopen_calls.append(url)
        if forbid_network:
            raise AssertionError(f"Unexpected network call forbidden by test: {url}")
        if url.endswith("/releases/latest"):
            if not latest_tag:
                raise urllib.error.URLError(f"no latest release configured for {url}")
            return _JsonHttpResp({"tag_name": latest_tag})
        if "/releases/tags/" in url:
            # Exercise real fallback to git+https wheel resolution offline.
            raise urllib.error.URLError(f"offline release metadata: {url}")
        if "/commits/" in url:
            sha_val = commit_sha() if callable(commit_sha) else commit_sha
            if not sha_val:
                raise urllib.error.URLError(f"no commit sha configured for {url}")
            return _JsonHttpResp({"sha": str(sha_val)})
        raise AssertionError(f"Unhandled urlopen URL in hermetic test harness: {url}")

    real_run = subprocess.run

    def _edge_subprocess_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        cmd_list = [str(part) for part in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
        if len(cmd_list) >= 4 and cmd_list[1:4] == ["-m", "pip", "install"]:
            pip_calls.append(cmd_list)
            if forbid_pip:
                raise AssertionError(f"Unexpected pip install forbidden by test: {cmd_list}")
            return subprocess.CompletedProcess(
                args=cmd_list,
                returncode=pip_returncode,
                stdout="",
                stderr=pip_stderr,
            )
        if "doctor" in cmd_list and "--json" in cmd_list:
            doctor_calls.append(cmd_list)
            payload = {"ok": doctor_ok, "checks": []}
            return subprocess.CompletedProcess(
                args=cmd_list,
                returncode=0 if doctor_ok else 1,
                stdout=json.dumps(payload),
                stderr="",
            )
        if len(cmd_list) >= 2 and cmd_list[0] == "git" and cmd_list[1] == "ls-remote":
            raise AssertionError(f"Unexpected git ls-remote forbidden by test: {cmd_list}")
        return real_run(cmd, *args, **kwargs)

    urllib_req_edge = types.SimpleNamespace(Request=urllib.request.Request, urlopen=_edge_urlopen)
    urllib_edge = types.SimpleNamespace(
        request=urllib_req_edge,
        parse=urllib.parse,
        error=urllib.error,
    )
    subproc_edge = types.SimpleNamespace(
        run=_edge_subprocess_run,
        CompletedProcess=subprocess.CompletedProcess,
        SubprocessError=subprocess.SubprocessError,
        CREATE_NO_WINDOW=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    monkeypatch.setattr(urllib.request, "urlopen", _edge_urlopen)
    monkeypatch.setattr(real_cli, "urllib", urllib_edge, raising=False)
    monkeypatch.setattr(real_cli, "subprocess", subproc_edge, raising=False)

    return {
        "cli": real_cli,
        "home_dir": resolved_home,
        "urlopen_calls": urlopen_calls,
        "pip_calls": pip_calls,
        "doctor_calls": doctor_calls,
    }


def test_cmd_upgrade_chain_local_main_and_exact_tag_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression test: strict-ancestor GitHub downgrade chains local_main safely.

    Verifies that ``upgrade_cmd.cmd_upgrade`` clones ``args`` with
    ``local_main=True`` (and ``from_github=auto_upgrade=latest=check=False``)
    when ``chain_local_main`` fires instead of calling ``pip install``,
    while ``--exact-tag`` explicitly bypasses the guard and proceeds through
    the real ``scripts.fractalpus_cli.cmd_upgrade`` flow.
    """
    from fractalpus.commands import upgrade_cmd
    import fractalpus.upgrade_cells as upgrade_cells

    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _init_git_repo(repo)
    _mark_self_repo(repo)
    _write_plugin_manifest(plugins_dir, "4.1.0")

    sha_a = _commit_file(repo, "app.py", "VERSION = '4.1.0'\n", "commit A v4.1.0")
    _git(repo, "tag", "v4.1.0")
    sha_b = _commit_file(repo, "app.py", "VERSION = '4.1.1-dev'\n", "commit B newer main")

    receipt = build_activation_receipt(
        activated_version="4.1.1-dev",
        activated_commit_sha=sha_b,
        python_site_packages={},
        plugin_json_version="4.1.0",
        native_binary_sha256="",
        recycled_mcp_pids=[],
        activated_utc="2026-06-01T12:00:00Z",
        source="local_main",
    )
    write_activation_receipts(receipt, repo_root=repo, plugins_dir=plugins_dir)

    harness = _install_real_cli_io_harness(
        tmp_path,
        monkeypatch,
        home_dir=home_dir,
        commit_sha=sha_a,
    )
    monkeypatch.setattr(
        upgrade_cells,
        "probe_all_local_pythons",
        lambda **_kw: {
            sys.executable: {
                "interpreter": sys.executable,
                "ok": True,
                "version": "4.1.0",
                "package_location": "/fake/site-packages/fractalpus/__init__.py",
                "is_site_packages": True,
                "error": "",
            }
        },
    )

    sync_calls: list[argparse.Namespace] = []

    def _spy_full_sync(ns: argparse.Namespace, **_kwargs: Any) -> dict[str, Any]:
        sync_calls.append(ns)
        return {"ok": True, "rc": 0, "receipt": receipt}

    monkeypatch.setattr(upgrade_cells, "run_local_main_with_full_sync", _spy_full_sync)

    # 1. Older tag without --exact-tag -> chains local_main with safe cloned flags
    args_blocked = _parse_upgrade_args(
        [
            "--repo", str(repo),
            "--repo-root", str(repo),
            "--plugins-dir", str(plugins_dir),
            "--from-github",
            "--ref", "v4.1.0",
            "--json",
            "--skip-cul-binaries",
            "--skip-native-binaries",
        ],
        home_dir=home_dir,
    )
    rc_blocked = upgrade_cmd.cmd_upgrade(args_blocked)
    capsys.readouterr()

    assert rc_blocked == 0
    assert harness["pip_calls"] == []
    assert harness["urlopen_calls"] == []
    assert len(sync_calls) == 1
    chained_ns = sync_calls[0]
    assert chained_ns.local_main is True
    assert chained_ns.from_github is False
    assert chained_ns.auto_upgrade is False
    assert chained_ns.latest is False
    assert chained_ns.check is False

    # 2. Same older tag WITH --exact-tag -> bypasses chain_local_main and runs real GitHub upgrade
    sync_calls.clear()
    args_override = _parse_upgrade_args(
        [
            "--repo", str(repo),
            "--repo-root", str(repo),
            "--plugins-dir", str(plugins_dir),
            "--from-github",
            "--ref", "v4.1.0",
            "--mode", "copy",
            "--exact-tag",
            "--json",
            "--skip-cul-binaries",
            "--skip-native-binaries",
        ],
        home_dir=home_dir,
    )

    rc_override = upgrade_cmd.cmd_upgrade(args_override)
    out_override = capsys.readouterr().out

    assert rc_override == 0, out_override
    assert sync_calls == []
    assert len(harness["pip_calls"]) == 1
    assert any("@v4.1.0" in part for part in harness["pip_calls"][0])
    payload_override = json.loads(out_override)
    assert payload_override["commit_sha"] == sha_a
    assert payload_override["ref"] == "v4.1.0"


# ---------------------------------------------------------------------------
# 11. Astra Pass-1 & gate fail-closed regression tests
# ---------------------------------------------------------------------------


def test_unrelated_editor_opening_mcp_notes_not_matched_and_default_kill_no_tree_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Editors opening filenames containing fractalpus/mcp/serve are never matched or killed."""
    import fractalpus.release_activation_gate as rag

    activated = "2026-06-01T12:00:00Z"
    procs = [
        {
            "pid": 60001,
            "started_utc": "2026-06-01T11:00:00Z",
            "cmdline": "code notes-fractalpus-mcp-serve.md",
        },
        {
            "pid": 60002,
            "started_utc": "2026-06-01T11:00:00Z",
            "cmdline": r"notepad.exe D:\docs\notes-fractalpus-mcp-serve.md",
        },
        {
            "pid": 60003,
            "started_utc": "2026-06-01T11:00:00Z",
            "cmdline": ["python", "-m", "fractalpus", "mcp", "serve", "--stdio"],
        },
        {
            "pid": 60004,
            "started_utc": "2026-06-01T11:00:00Z",
            "cmdline": "fractalpus mcp serve --stdio",
        },
    ]

    alive = list(procs)
    killed: list[int] = []

    def _kill_and_remove(pid: int) -> bool:
        killed.append(pid)
        alive[:] = [p for p in alive if p["pid"] != pid]
        return True

    res = find_and_recycle_stale_mcp_pids(
        activated,
        auto_recycle=True,
        process_lister=lambda: list(alive),
        process_killer=_kill_and_remove,
        verify_delay_s=0.0,
    )
    assert res["ok"] is True
    assert res["stale_pids"] == [60003, 60004]
    assert killed == [60003, 60004]
    assert {p["pid"] for p in alive} == {60001, 60002}

    # Verify _default_kill_pid on Windows omits /T tree-kill flag.
    captured_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(list(cmd))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(rag.os, "name", "nt")
    monkeypatch.setattr(rag.subprocess, "run", _fake_run)
    target_pid = os.getpid() + 1000
    assert rag._default_kill_pid(target_pid) is True
    assert captured_cmds == [["taskkill", "/F", "/PID", str(target_pid)]]
    assert "/T" not in captured_cmds[0]


def test_surviving_stale_mcp_pid_fails_gate(tmp_path: Path) -> None:
    """A killed MCP PID that still appears on re-query must fail closed."""
    env = _make_valid_env(tmp_path, activated_utc="2026-06-01T12:00:00Z")
    persistent_procs = [
        {
            "pid": 61001,
            "started_utc": "2026-06-01T11:00:00Z",
            "cmdline": "fractalpus mcp serve --stdio",
        }
    ]
    direct = find_and_recycle_stale_mcp_pids(
        "2026-06-01T12:00:00Z",
        auto_recycle=True,
        process_lister=lambda: list(persistent_procs),
        process_killer=lambda _pid: True,
        verify_retries=2,
        verify_delay_s=0.0,
    )
    assert direct["ok"] is False
    assert direct["recycled_pids"] == []
    assert direct["failed_pids"] == [61001]
    assert direct["remaining_stale_pids"] == [61001]

    gate_res = verify_live_release(
        repo_root=env["repo"],
        plugins_dir=env["plugins_dir"],
        home_dir=env["home_dir"],
        auto_recycle_stale_mcp=True,
        python_prober=_ok_python_prober("4.1.0"),
        native_runner=_ok_native_runner("4.1.0"),
        process_lister=lambda: list(persistent_procs),
        process_killer=lambda _pid: True,
    )
    assert gate_res["ok"] is False
    assert 61001 in gate_res["checks"]["mcp_processes"]["remaining_stale_pids"]
    assert gate_res["errors"]


def test_verify_live_release_missing_or_empty_receipt_fails_closed(tmp_path: Path) -> None:
    """Missing activation receipt or empty activated_utc must fail closed."""
    # Subcase A: no receipt files at all
    env_missing = _make_valid_env(tmp_path / "no_receipt")
    (env_missing["repo"] / REPO_RECEIPT_REL_PATH).unlink()
    (env_missing["plugins_dir"] / "fractalpus" / PLUGIN_RECEIPT_NAME).unlink()

    res_missing = verify_live_release(
        repo_root=env_missing["repo"],
        plugins_dir=env_missing["plugins_dir"],
        home_dir=env_missing["home_dir"],
        python_prober=_ok_python_prober("4.1.0"),
        native_runner=_ok_native_runner("4.1.0"),
        process_lister=lambda: [],
    )
    assert res_missing["ok"] is False
    assert res_missing["errors"]
    assert res_missing["checks"]["activation_receipt"]["ok"] is False
    assert res_missing["checks"]["mcp_processes"]["ok"] is False

    # Subcase B: receipt file exists with empty activated_utc
    env_empty = _make_valid_env(tmp_path / "empty_utc")
    empty_receipt = {
        "schema_version": SCHEMA_VERSION,
        "activated_version": "4.1.0",
        "activated_commit_sha": env_empty["sha"],
        "3x_python_site_packages": {},
        "plugin_json_version": "4.1.0",
        "native_binary_sha256": env_empty["native_sha"],
        "recycled_mcp_pids": [],
        "activated_utc": "",
        "source": "test_fixture",
    }
    write_activation_receipts(
        empty_receipt,
        repo_root=env_empty["repo"],
        plugins_dir=env_empty["plugins_dir"],
    )

    res_empty = verify_live_release(
        repo_root=env_empty["repo"],
        plugins_dir=env_empty["plugins_dir"],
        home_dir=env_empty["home_dir"],
        python_prober=_ok_python_prober("4.1.0"),
        native_runner=_ok_native_runner("4.1.0"),
        process_lister=lambda: [],
    )
    assert res_empty["ok"] is False
    assert res_empty["errors"]
    assert res_empty["checks"]["activation_receipt"]["ok"] is False
    assert res_empty["checks"]["mcp_processes"]["ok"] is False


def test_mcp_unparseable_and_missing_start_time_fail_closed() -> None:
    """MCP processes with unparseable or missing start times are treated as stale/unverified."""
    procs = [
        {
            "pid": 62001,
            "started_utc": "not-a-timestamp",
            "cmdline": "fractalpus mcp serve --stdio",
        },
        {
            "pid": 62002,
            "cmdline": "python -m fractalpus mcp serve --stdio",
        },
        {
            "pid": 62003,
            "started_utc": "2026-06-01T12:05:00Z",
            "cmdline": "python -m fractalpus mcp serve --stdio",
        },
    ]

    res = find_and_recycle_stale_mcp_pids(
        "2026-06-01T12:00:00Z",
        auto_recycle=False,
        process_lister=lambda: list(procs),
        process_killer=lambda _pid: True,
    )
    assert res["ok"] is False
    assert res["stale_pids"] == [62001, 62002]
    assert res["unverified_start_pids"] == [62001, 62002]
    assert res["remaining_stale_pids"] == [62001, 62002]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"ok": False, "version": "4.1.0"},
        {"ok": True},
        {"ok": True, "version": "   "},
        {"ok": True, "version": 410},
    ],
)
def test_verify_native_binary_live_rejects_empty_false_and_missing_version(
    tmp_path: Path, payload: dict[str, Any]
) -> None:
    bin_path = tmp_path / _native_bin_name()
    content = b"fake-native-bin"
    bin_path.write_bytes(content)
    good_sha = _sha256_bytes(content)

    res = verify_native_binary_live(
        bin_path,
        expected_sha256=good_sha,
        runner=lambda cmd, timeout=10.0: subprocess.CompletedProcess(
            cmd, 0, json.dumps(payload), ""
        ),
    )
    assert res["ok"] is False
    assert res["error"]


def test_read_activation_receipt_prefers_newer_plugin_receipt_over_stale_repo(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    repo.mkdir()
    (plugins_dir / "fractalpus").mkdir(parents=True)

    stale_repo_receipt = build_activation_receipt(
        activated_version="4.0.0",
        activated_commit_sha="1" * 40,
        python_site_packages={},
        plugin_json_version="4.0.0",
        native_binary_sha256="",
        recycled_mcp_pids=[],
        activated_utc="2026-01-01T00:00:00Z",
        source="stale_repo",
    )
    newer_plugin_receipt = build_activation_receipt(
        activated_version="4.1.0",
        activated_commit_sha="2" * 40,
        python_site_packages={},
        plugin_json_version="4.1.0",
        native_binary_sha256="",
        recycled_mcp_pids=[],
        activated_utc="2026-06-01T12:00:00Z",
        source="live_plugin",
    )
    write_activation_receipts(stale_repo_receipt, repo_root=repo)
    write_activation_receipts(newer_plugin_receipt, plugins_dir=plugins_dir)

    chosen = read_activation_receipt(repo_root=repo, plugins_dir=plugins_dir)
    assert chosen is not None
    assert chosen["activated_version"] == "4.1.0"
    assert chosen["source"] == "live_plugin"

    # Tie timestamp prefers plugin receipt
    tie_repo_receipt = dict(stale_repo_receipt, activated_utc="2026-06-01T12:00:00Z")
    write_activation_receipts(tie_repo_receipt, repo_root=repo)
    chosen_tie = read_activation_receipt(repo_root=repo, plugins_dir=plugins_dir)
    assert chosen_tie is not None
    assert chosen_tie["source"] == "live_plugin"

    # Strictly newer repo receipt wins
    future_repo_receipt = dict(
        stale_repo_receipt,
        activated_version="4.2.0",
        activated_utc="2026-07-01T00:00:00Z",
    )
    write_activation_receipts(future_repo_receipt, repo_root=repo)
    chosen_future = read_activation_receipt(repo_root=repo, plugins_dir=plugins_dir)
    assert chosen_future is not None
    assert chosen_future["activated_version"] == "4.2.0"

    # Unparseable repo timestamp prefers plugin receipt
    bad_repo_receipt = dict(stale_repo_receipt, activated_utc="not-a-date")
    write_activation_receipts(bad_repo_receipt, repo_root=repo)
    chosen_bad = read_activation_receipt(repo_root=repo, plugins_dir=plugins_dir)
    assert chosen_bad is not None
    assert chosen_bad["source"] == "live_plugin"


def test_write_activation_receipts_locked_target_degrades_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fractalpus.upgrade_cells.activation_receipt as ar

    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    repo.mkdir()
    (plugins_dir / "fractalpus").mkdir(parents=True)

    receipt = build_activation_receipt(
        activated_version="4.1.0",
        activated_commit_sha="a" * 40,
        python_site_packages={},
        plugin_json_version="4.1.0",
        native_binary_sha256="",
        recycled_mcp_pids=[],
        activated_utc="2026-06-01T12:00:00Z",
        source="lock_test",
    )

    real_replace = os.replace
    repo_dest = (repo / REPO_RECEIPT_REL_PATH).resolve()

    def _lock_repo_replace(src: Any, dst: Any) -> None:
        if Path(dst).resolve() == repo_dest:
            raise _make_winerror_32("receipt file locked")
        real_replace(src, dst)

    monkeypatch.setattr(ar.os, "replace", _lock_repo_replace)
    monkeypatch.setattr(ar.time, "sleep", lambda _s: None)

    written = write_activation_receipts(receipt, repo_root=repo, plugins_dir=plugins_dir)
    assert "plugin_receipt" in written
    assert "repo_receipt" not in written
    assert "write_errors" in written
    assert "repo_receipt" in written["write_errors"]
    assert read_activation_receipt(plugins_dir=plugins_dir) == receipt

    # Both locked also degrades cleanly without raising
    def _lock_all_replace(src: Any, dst: Any) -> None:
        raise _make_winerror_32("all locked")

    monkeypatch.setattr(ar.os, "replace", _lock_all_replace)
    both_locked = write_activation_receipts(receipt, repo_root=repo, plugins_dir=plugins_dir)
    assert "repo_receipt" not in both_locked
    assert "plugin_receipt" not in both_locked
    assert set(both_locked.get("write_errors", {}).keys()) >= {"repo_receipt", "plugin_receipt"}


def test_sync_native_binary_preserves_unrelated_sha256sums_entries(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    bin_dir = home_dir / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    sums_path = bin_dir / "SHA256SUMS.txt"
    comment_line = "# checksums manifest"
    unrelated_line = f"{'d' * 64}  other-tool.exe"
    sums_path.write_text(
        "\n".join(
            [
                comment_line,
                unrelated_line,
                f"{'1' * 64}  fractalpus-native.exe",
                f"{'2' * 64}  fractalpus-native",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    src = tmp_path / "build" / _native_bin_name()
    src.parent.mkdir(parents=True)
    payload = b"updated-native-binary"
    src.write_bytes(payload)
    expected_sha = _sha256_bytes(payload)

    res = sync_native_binary_to_local_bin(src, home_dir=home_dir)
    assert res["ok"] is True

    lines = sums_path.read_text(encoding="utf-8").splitlines()
    assert comment_line in lines
    assert unrelated_line in lines
    native_lines = [ln for ln in lines if "fractalpus-native" in ln]
    assert native_lines == [f"{expected_sha}  {_native_bin_name()}"]


def test_dry_run_verify_live_release_is_non_destructive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--dry-run --verify-live-release must disable MCP recycle and shadow eviction."""
    import fractalpus.release_activation_gate as rag
    import fractalpus.upgrade_cells as upgrade_cells
    from fractalpus.commands import upgrade_cmd

    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _init_git_repo(repo)
    sha = _commit_file(repo, "pyproject.toml", '[project]\nversion = "4.1.0"\n', "v4.1.0")
    _write_plugin_manifest(plugins_dir, "4.1.0")
    shadow = plugins_dir / ".fractalpus.prev_known_good"
    shadow.mkdir(parents=True)
    (shadow / "keep.txt").write_text("keep", encoding="utf-8")

    gate_calls: list[dict[str, Any]] = []

    def _spy_gate(**kwargs: Any) -> dict[str, Any]:
        gate_calls.append(dict(kwargs))
        return {"ok": True, "errors": [], "latest_release_tag": "v4.1.0"}

    harness = _install_real_cli_io_harness(
        tmp_path,
        monkeypatch,
        home_dir=home_dir,
        commit_sha=sha,
        forbid_pip=True,
    )
    monkeypatch.setattr(rag, "verify_live_release", _spy_gate)
    monkeypatch.setattr(
        upgrade_cells,
        "run_local_main_with_full_sync",
        lambda _ns, **_kw: {"ok": True, "rc": 0},
    )

    # 1. --local-main --dry-run --verify-live-release
    args_local = _parse_upgrade_args(
        [
            "--repo", str(repo),
            "--repo-root", str(repo),
            "--plugins-dir", str(plugins_dir),
            "--local-main",
            "--dry-run",
            "--verify-live-release",
            "--json",
            "--skip-cul-binaries",
            "--skip-native-binaries",
        ],
        home_dir=home_dir,
    )
    rc_local = upgrade_cmd.cmd_upgrade(args_local)
    capsys.readouterr()
    assert rc_local == 0
    assert len(gate_calls) == 1
    assert gate_calls[0]["auto_recycle_stale_mcp"] is False
    assert gate_calls[0]["evict_shadows"] is False
    assert shadow.exists()

    # 2. --from-github --dry-run --verify-live-release
    gate_calls.clear()
    args_gh = _parse_upgrade_args(
        [
            "--repo", str(repo),
            "--repo-root", str(repo),
            "--plugins-dir", str(plugins_dir),
            "--from-github",
            "--ref", "main",
            "--dry-run",
            "--verify-live-release",
            "--json",
            "--skip-cul-binaries",
            "--skip-native-binaries",
        ],
        home_dir=home_dir,
    )
    rc_gh = upgrade_cmd.cmd_upgrade(args_gh)
    out_gh = capsys.readouterr().out
    assert rc_gh == 0, out_gh
    assert harness["pip_calls"] == []
    assert not (repo / ".ops" / "fractalpus.lock.json").exists()
    assert json.loads(out_gh)["dry_run"] is True
    assert len(gate_calls) == 1
    assert gate_calls[0]["auto_recycle_stale_mcp"] is False
    assert gate_calls[0]["evict_shadows"] is False
    assert shadow.exists()


def test_local_main_json_single_valid_doc_and_nonzero_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--local-main --json emits one valid JSON document and fails non-zero when ok=False or gate fails."""
    import fractalpus.upgrade_cells as upgrade_cells
    from fractalpus.commands import upgrade_cmd

    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    repo.mkdir()
    plugins_dir.mkdir()
    home_dir.mkdir()

    base_args = {
        "repo": str(repo),
        "repo_root": str(repo),
        "plugins_dir": str(plugins_dir),
        "home_dir": str(home_dir),
        "local_main": True,
        "dry_run": False,
        "check": False,
        "json": True,
    }

    # Subcase A: noisy stdout inside runner -> still single valid JSON document
    def _noisy_ok_sync(_ns: argparse.Namespace, **_kw: Any) -> dict[str, Any]:
        print("noisy step 1")
        print("noisy step 2")
        return {"ok": True, "rc": 0}

    monkeypatch.setattr(upgrade_cells, "run_local_main_with_full_sync", _noisy_ok_sync)
    rc_ok = upgrade_cmd.cmd_upgrade(argparse.Namespace(**base_args, verify_live_release=False))
    out_ok = capsys.readouterr().out
    assert rc_ok == 0
    payload_ok = json.loads(out_ok)
    assert payload_ok["ok"] is True

    # Subcase B: runner reports ok=False -> non-zero exit + ok=False
    monkeypatch.setattr(
        upgrade_cells,
        "run_local_main_with_full_sync",
        lambda _ns, **_kw: {"ok": False, "rc": 1, "error": "sync failed"},
    )
    rc_fail = upgrade_cmd.cmd_upgrade(argparse.Namespace(**base_args, verify_live_release=False))
    out_fail = capsys.readouterr().out
    assert rc_fail != 0
    payload_fail = json.loads(out_fail)
    assert payload_fail["ok"] is False

    # Subcase C: runner ok=True, gate fails -> non-zero exit + payload ok=False
    import fractalpus.release_activation_gate as rag

    monkeypatch.setattr(
        upgrade_cells,
        "run_local_main_with_full_sync",
        lambda _ns, **_kw: {"ok": True, "rc": 0},
    )
    monkeypatch.setattr(
        rag,
        "verify_live_release",
        lambda **_kw: {"ok": False, "errors": ["stale version"]},
    )
    rc_gate = upgrade_cmd.cmd_upgrade(argparse.Namespace(**base_args, verify_live_release=True))
    out_gate = capsys.readouterr().out
    assert rc_gate != 0
    payload_gate = json.loads(out_gate)
    assert payload_gate["ok"] is False
    assert payload_gate["live_release_gate"]["ok"] is False


def test_metadata_sync_only_equal_sha_blocks_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Equal-SHA target yields metadata_sync_only and skips both cli.cmd_upgrade and local-main sync."""
    import fractalpus.upgrade_cells as upgrade_cells
    from fractalpus.commands import upgrade_cmd

    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _init_git_repo(repo)
    _mark_self_repo(repo)
    _write_plugin_manifest(plugins_dir, "4.1.0")
    sha_a = _commit_file(repo, "app.py", "VERSION = '4.1.0'\n", "v4.1.0")
    _git(repo, "tag", "v4.1.0")

    receipt = build_activation_receipt(
        activated_version="4.1.0",
        activated_commit_sha=sha_a,
        python_site_packages={},
        plugin_json_version="4.1.0",
        native_binary_sha256="",
        recycled_mcp_pids=[],
        activated_utc="2026-06-01T12:00:00Z",
        source="local_main",
    )
    write_activation_receipts(receipt, repo_root=repo, plugins_dir=plugins_dir)

    guard = evaluate_monotonic_guard(
        repo_root=repo,
        plugins_dir=plugins_dir,
        target_commit_sha=sha_a,
        target_ref="v4.1.0",
        exact_tag=False,
    )
    assert guard["allow_github_overwrite"] is False
    assert guard["recommended_action"] == "metadata_sync_only"

    harness = _install_real_cli_io_harness(
        tmp_path,
        monkeypatch,
        home_dir=home_dir,
        forbid_network=True,
        forbid_pip=True,
    )
    sync_calls: list[argparse.Namespace] = []
    monkeypatch.setattr(
        upgrade_cells,
        "run_local_main_with_full_sync",
        lambda ns, **_kw: (sync_calls.append(ns) or {"ok": True, "rc": 0}),
    )

    args = _parse_upgrade_args(
        [
            "--repo", str(repo),
            "--repo-root", str(repo),
            "--plugins-dir", str(plugins_dir),
            "--from-github",
            "--ref", "v4.1.0",
            "--json",
            "--skip-cul-binaries",
            "--skip-native-binaries",
        ],
        home_dir=home_dir,
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    out = capsys.readouterr().out
    assert rc == 0
    assert harness["urlopen_calls"] == []
    assert harness["pip_calls"] == []
    assert sync_calls == []
    payload = json.loads(out)
    assert payload["status"] == "metadata_sync_only"
    assert payload["changed"] is False


def test_older_local_main_blocked_from_chain_local_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When local HEAD is older than activated commit, downgrade chain_local_main to metadata_sync_only."""
    import fractalpus.upgrade_cells as upgrade_cells
    from fractalpus.commands import upgrade_cmd

    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _init_git_repo(repo)
    _mark_self_repo(repo)
    _write_plugin_manifest(plugins_dir, "4.1.0")
    sha_a = _commit_file(repo, "app.py", "VERSION = '4.1.0'\n", "commit A")
    _git(repo, "tag", "v4.1.0")
    sha_b = _commit_file(repo, "app.py", "VERSION = '4.1.1-dev'\n", "commit B")
    # Move local HEAD back to older commit A while receipt records newer commit B
    _git(repo, "reset", "--hard", sha_a)

    receipt = build_activation_receipt(
        activated_version="4.1.1-dev",
        activated_commit_sha=sha_b,
        python_site_packages={},
        plugin_json_version="4.1.0",
        native_binary_sha256="",
        recycled_mcp_pids=[],
        activated_utc="2026-06-01T12:00:00Z",
        source="local_main",
    )
    write_activation_receipts(receipt, repo_root=repo, plugins_dir=plugins_dir)

    guard = evaluate_monotonic_guard(
        repo_root=repo,
        plugins_dir=plugins_dir,
        target_commit_sha=sha_a,
        target_ref="v4.1.0",
        exact_tag=False,
    )
    assert guard["allow_github_overwrite"] is False
    assert guard["recommended_action"] == "metadata_sync_only"

    # Also verify CLI defense-in-depth when guard returns chain_local_main
    monkeypatch.setattr(
        upgrade_cells,
        "evaluate_monotonic_guard",
        lambda **_kw: {
            "allow_github_overwrite": False,
            "recommended_action": "chain_local_main",
            "activated_commit_sha": sha_b,
            "target_commit_sha": sha_a,
            "reason": "forced chain test",
        },
    )
    harness = _install_real_cli_io_harness(
        tmp_path,
        monkeypatch,
        home_dir=home_dir,
        forbid_network=True,
        forbid_pip=True,
    )
    sync_calls: list[argparse.Namespace] = []
    monkeypatch.setattr(
        upgrade_cells,
        "run_local_main_with_full_sync",
        lambda ns, **_kw: (sync_calls.append(ns) or {"ok": True, "rc": 0}),
    )

    args = _parse_upgrade_args(
        [
            "--repo", str(repo),
            "--repo-root", str(repo),
            "--plugins-dir", str(plugins_dir),
            "--from-github",
            "--ref", "v4.1.0",
            "--json",
            "--skip-cul-binaries",
            "--skip-native-binaries",
        ],
        home_dir=home_dir,
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    out = capsys.readouterr().out
    assert rc == 0
    assert sync_calls == []
    assert harness["urlopen_calls"] == []
    assert harness["pip_calls"] == []
    payload = json.loads(out)
    assert payload["status"] == "metadata_sync_only"
    assert payload["monotonic_guard"]["recommended_action"] == "metadata_sync_only"


def test_latest_resolves_tag_before_monotonic_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--latest resolves the release tag before invoking evaluate_monotonic_guard."""
    import fractalpus.upgrade_cells as upgrade_cells
    from fractalpus.commands import upgrade_cmd

    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _init_git_repo(repo)
    _mark_self_repo(repo)
    _write_plugin_manifest(plugins_dir, "4.1.0")
    _commit_file(repo, "app.py", "VERSION = '4.1.0'\n", "v4.1.0")
    _git(repo, "tag", "v4.1.0")

    guard_calls: list[dict[str, Any]] = []

    def _spy_guard(**kwargs: Any) -> dict[str, Any]:
        guard_calls.append(dict(kwargs))
        return {
            "allow_github_overwrite": False,
            "recommended_action": "metadata_sync_only",
            "reason": "spy stop",
        }

    harness = _install_real_cli_io_harness(
        tmp_path,
        monkeypatch,
        home_dir=home_dir,
        latest_tag="v4.1.0",
        forbid_pip=True,
    )
    monkeypatch.setattr(upgrade_cells, "evaluate_monotonic_guard", _spy_guard)

    args = _parse_upgrade_args(
        [
            "--repo", str(repo),
            "--repo-root", str(repo),
            "--plugins-dir", str(plugins_dir),
            "--latest",
            "--json",
            "--skip-cul-binaries",
            "--skip-native-binaries",
        ],
        home_dir=home_dir,
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    capsys.readouterr()
    assert rc == 0
    assert any(u.endswith("/releases/latest") for u in harness["urlopen_calls"])
    assert harness["pip_calls"] == []
    assert len(guard_calls) == 1
    assert guard_calls[0]["target_ref"] == "v4.1.0"


def test_fractalpus_managed_only_install_still_runs_monotonic_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Install with only .fractalpus-managed (no receipts) must still run monotonic guard."""
    import fractalpus.upgrade_cells as upgrade_cells
    from fractalpus.commands import upgrade_cmd

    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _init_git_repo(repo)
    _mark_self_repo(repo)
    plugin_dir = _write_plugin_manifest(plugins_dir, "4.1.0")
    _commit_file(repo, "app.py", "VERSION = '4.1.0'\n", "v4.1.0")
    _git(repo, "tag", "v4.1.0")
    sha_b = _commit_file(repo, "app.py", "VERSION = '4.1.1-dev'\n", "newer main")

    # No .activation_receipt.json and no .ops/live_release_activation_receipt.json
    (plugin_dir / ".fractalpus-managed").write_text(
        json.dumps({"commit_sha": sha_b}), encoding="utf-8"
    )
    assert not (plugin_dir / PLUGIN_RECEIPT_NAME).exists()
    assert not (repo / REPO_RECEIPT_REL_PATH).exists()

    orig_guard = upgrade_cells.evaluate_monotonic_guard
    guard_calls: list[dict[str, Any]] = []

    def _spy_guard(**kwargs: Any) -> dict[str, Any]:
        res = orig_guard(**kwargs)
        guard_calls.append(res)
        return res

    harness = _install_real_cli_io_harness(
        tmp_path,
        monkeypatch,
        home_dir=home_dir,
        forbid_network=True,
        forbid_pip=True,
    )
    monkeypatch.setattr(upgrade_cells, "evaluate_monotonic_guard", _spy_guard)
    monkeypatch.setattr(
        upgrade_cells,
        "run_local_main_with_full_sync",
        lambda _ns, **_kw: {"ok": True, "rc": 0},
    )

    args = _parse_upgrade_args(
        [
            "--repo", str(repo),
            "--repo-root", str(repo),
            "--plugins-dir", str(plugins_dir),
            "--from-github",
            "--ref", "v4.1.0",
            "--json",
            "--skip-cul-binaries",
            "--skip-native-binaries",
        ],
        home_dir=home_dir,
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    capsys.readouterr()
    assert rc == 0
    assert len(guard_calls) == 1
    assert guard_calls[0]["allow_github_overwrite"] is False
    assert guard_calls[0]["activated_commit_sha"] == sha_b
    assert harness["urlopen_calls"] == []
    assert harness["pip_calls"] == []


def test_text_mode_github_activation_records_lockfile_or_remote_sha_not_local_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Text-mode GitHub activation records lockfile/remote commit SHA, never local repo HEAD."""
    import fractalpus.upgrade_cells as upgrade_cells
    from fractalpus.commands import upgrade_cmd

    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _init_git_repo(repo)
    _write_plugin_manifest(plugins_dir, "4.1.0")
    local_head_sha = _commit_file(repo, "app.py", "VERSION = '4.1.0'\n", "local head")
    remote_sha = "f" * 40

    monkeypatch.setattr(
        upgrade_cells,
        "probe_all_local_pythons",
        lambda **_kw: {
            sys.executable: {
                "interpreter": sys.executable,
                "ok": True,
                "version": "4.1.0",
                "package_location": "/fake/site-packages/fractalpus/__init__.py",
                "is_site_packages": True,
                "error": "",
            }
        },
    )
    monkeypatch.setattr(
        upgrade_cells,
        "evaluate_monotonic_guard",
        lambda **_kw: {
            "allow_github_overwrite": True,
            "recommended_action": "proceed_github",
            "target_commit_sha": "",
        },
    )

    harness = _install_real_cli_io_harness(
        tmp_path,
        monkeypatch,
        home_dir=home_dir,
        commit_sha=remote_sha,
    )

    # Subcase A: lockfile present with remote_sha -> receipt uses remote_sha, NOT local_head_sha
    lock_path = repo / ".ops" / "fractalpus.lock.json"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(json.dumps({"commit_sha": remote_sha}), encoding="utf-8")

    text_args = _parse_upgrade_args(
        [
            "--repo", str(repo),
            "--repo-root", str(repo),
            "--plugins-dir", str(plugins_dir),
            "--from-github",
            "--ref", "main",
            "--mode", "copy",
            "--skip-cul-binaries",
            "--skip-native-binaries",
        ],
        home_dir=home_dir,
    )
    rc_lock = upgrade_cmd.cmd_upgrade(text_args)
    capsys.readouterr()
    assert rc_lock == 0
    assert len(harness["pip_calls"]) == 1
    receipt_lock = read_activation_receipt(repo_root=repo, plugins_dir=plugins_dir)
    assert receipt_lock is not None
    assert receipt_lock["activated_commit_sha"] == remote_sha
    assert receipt_lock["activated_commit_sha"] != local_head_sha

    # Subcase B: no lockfile and no remote SHA -> records empty SHA, NOT local_head_sha
    lock_path.unlink()
    monkeypatch.setattr(harness["cli"], "cmd_upgrade", lambda _args: 0)
    rc_empty = upgrade_cmd.cmd_upgrade(text_args)
    capsys.readouterr()
    assert rc_empty == 0
    receipt_empty = read_activation_receipt(repo_root=repo, plugins_dir=plugins_dir)
    assert receipt_empty is not None
    assert receipt_empty["activated_commit_sha"] == ""
    assert receipt_empty["activated_commit_sha"] != local_head_sha


def test_native_refresh_failure_does_not_record_stale_native_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """warn_offline_fallback native refresh must never certify stale ~/.local/bin bytes."""
    import fractalpus.upgrade_cells as upgrade_cells
    from fractalpus.commands import upgrade_cmd

    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _init_git_repo(repo)
    _mark_self_repo(repo)
    _write_plugin_manifest(plugins_dir, "4.1.0")
    sha = _commit_file(repo, "app.py", "VERSION = '4.1.0'\n", "v4.1.0")

    stale_native = default_user_local_bin_native_path(home_dir=home_dir)
    stale_native.parent.mkdir(parents=True, exist_ok=True)
    stale_bytes = b"stale-native-binary-bytes"
    stale_native.write_bytes(stale_bytes)
    stale_sha = _sha256_bytes(stale_bytes)

    monkeypatch.setattr(
        upgrade_cells,
        "probe_all_local_pythons",
        lambda **_kw: {
            sys.executable: {
                "interpreter": sys.executable,
                "ok": True,
                "version": "4.1.0",
                "package_location": "/fake/site-packages/fractalpus/__init__.py",
                "is_site_packages": True,
                "error": "",
            }
        },
    )
    import fractalpus.native_cutover.installer as native_installer

    monkeypatch.setattr(
        upgrade_cells,
        "evaluate_monotonic_guard",
        lambda **_kw: {
            "allow_github_overwrite": True,
            "recommended_action": "proceed_github",
            "target_commit_sha": sha,
        },
    )

    class _OfflineNativeInstaller:
        def install_unified_from_github_release(self, _version: str) -> Any:
            raise RuntimeError("network offline")

    monkeypatch.setattr(
        native_installer,
        "NativeBinaryInstaller",
        _OfflineNativeInstaller,
    )

    harness = _install_real_cli_io_harness(
        tmp_path,
        monkeypatch,
        home_dir=home_dir,
        commit_sha=sha,
    )

    args = _parse_upgrade_args(
        [
            "--repo", str(repo),
            "--repo-root", str(repo),
            "--plugins-dir", str(plugins_dir),
            "--from-github",
            "--ref", "v4.1.0",
            "--mode", "copy",
            "--json",
            "--skip-cul-binaries",
        ],
        home_dir=home_dir,
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    out = capsys.readouterr().out
    assert rc == 0, out
    payload = json.loads(out)
    assert payload["native_binaries_refresh"] == "warn_offline_fallback"
    assert len(harness["pip_calls"]) == 1

    receipt = read_activation_receipt(repo_root=repo, plugins_dir=plugins_dir)
    assert receipt is not None
    assert receipt["native_binary_sha256"] == ""
    assert receipt["native_binary_sha256"] != stale_sha


def test_block_unverified_monotonic_guard_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """block_unverified from evaluate_monotonic_guard must fail closed without calling installers."""
    import fractalpus.upgrade_cells as upgrade_cells
    from fractalpus.commands import upgrade_cmd

    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _init_git_repo(repo)
    _mark_self_repo(repo)
    _write_plugin_manifest(plugins_dir, "4.1.0")
    _commit_file(repo, "app.py", "VERSION = '4.1.0'\n", "v4.1.0")

    monkeypatch.setattr(
        upgrade_cells,
        "evaluate_monotonic_guard",
        lambda **_kw: {
            "allow_github_overwrite": False,
            "recommended_action": "block_unverified",
            "activated_commit_sha": "a" * 40,
            "target_commit_sha": "",
            "reason": "unresolved target SHA",
        },
    )

    harness = _install_real_cli_io_harness(
        tmp_path,
        monkeypatch,
        home_dir=home_dir,
        forbid_network=True,
        forbid_pip=True,
    )
    sync_calls: list[argparse.Namespace] = []
    monkeypatch.setattr(
        upgrade_cells,
        "run_local_main_with_full_sync",
        lambda ns, **_kw: (sync_calls.append(ns) or {"ok": True, "rc": 0}),
    )

    base_argv = [
        "--repo", str(repo),
        "--repo-root", str(repo),
        "--plugins-dir", str(plugins_dir),
        "--from-github",
        "--ref", "v9.9.9",
        "--skip-cul-binaries",
        "--skip-native-binaries",
    ]

    # JSON mode
    rc_json = upgrade_cmd.cmd_upgrade(_parse_upgrade_args([*base_argv, "--json"], home_dir=home_dir))
    out_json = capsys.readouterr().out
    assert rc_json == 1
    assert harness["urlopen_calls"] == []
    assert harness["pip_calls"] == []
    assert sync_calls == []
    payload = json.loads(out_json)
    assert payload["ok"] is False
    assert payload["status"] == "block_unverified"
    assert payload["changed"] is False

    # Text mode
    rc_text = upgrade_cmd.cmd_upgrade(_parse_upgrade_args(base_argv, home_dir=home_dir))
    err_text = capsys.readouterr().err
    assert rc_text == 1
    assert harness["urlopen_calls"] == []
    assert harness["pip_calls"] == []
    assert sync_calls == []
    assert "block_unverified" in err_text


def test_text_mode_github_activation_does_not_leak_local_main_sha_without_lockfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When .ops/fractalpus.lock.json is absent, local main SHA from guard must not leak into receipt."""
    import fractalpus.upgrade_cells as upgrade_cells
    from fractalpus.commands import upgrade_cmd

    repo = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _init_git_repo(repo)
    _write_plugin_manifest(plugins_dir, "4.1.0")
    local_main_sha = _commit_file(repo, "app.py", "VERSION = '4.1.0'\n", "local main commit")
    _git(repo, "branch", "-M", "main")
    assert not (repo / ".ops" / "fractalpus.lock.json").exists()

    monkeypatch.setattr(
        upgrade_cells,
        "probe_all_local_pythons",
        lambda **_kw: {
            sys.executable: {
                "interpreter": sys.executable,
                "ok": True,
                "version": "4.1.0",
                "package_location": "/fake/site-packages/fractalpus/__init__.py",
                "is_site_packages": True,
                "error": "",
            }
        },
    )
    # Simulate real evaluate_monotonic_guard returning local main's SHA as target_commit_sha
    monkeypatch.setattr(
        upgrade_cells,
        "evaluate_monotonic_guard",
        lambda **_kw: {
            "allow_github_overwrite": True,
            "recommended_action": "proceed_github",
            "target_commit_sha": local_main_sha,
        },
    )

    harness = _install_real_cli_io_harness(
        tmp_path,
        monkeypatch,
        home_dir=home_dir,
        commit_sha="d" * 40,
    )
    # Keep .ops/fractalpus.lock.json absent via public cli.cmd_upgrade boundary so
    # upgrade_cmd's receipt fallback order is exercised without patching private helpers.
    monkeypatch.setattr(harness["cli"], "cmd_upgrade", lambda _args: 0)

    args = _parse_upgrade_args(
        [
            "--repo", str(repo),
            "--repo-root", str(repo),
            "--plugins-dir", str(plugins_dir),
            "--from-github",
            "--ref", "main",
            "--mode", "copy",
            "--skip-cul-binaries",
            "--skip-native-binaries",
        ],
        home_dir=home_dir,
    )
    rc = upgrade_cmd.cmd_upgrade(args)
    capsys.readouterr()
    assert rc == 0

    receipt = read_activation_receipt(repo_root=repo, plugins_dir=plugins_dir)
    assert receipt is not None
    assert receipt["activated_commit_sha"] == ""
    assert receipt["activated_commit_sha"] != local_main_sha


def test_non_git_downstream_from_github_sequence_and_force_reinstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Non-git downstream repos skip local-git monotonic guard across initial, equal-SHA, --force, and new-SHA runs."""
    import fractalpus.upgrade_cells as upgrade_cells
    from fractalpus.commands import upgrade_cmd

    repo = tmp_path / "downstream_non_git"
    repo.mkdir(parents=True)
    plugins_dir = tmp_path / "plugins"
    home_dir = tmp_path / "home"
    _write_plugin_manifest(plugins_dir, "4.1.0")
    assert not (repo / ".git").exists()

    monkeypatch.setattr(
        upgrade_cells,
        "probe_all_local_pythons",
        lambda **_kw: {
            sys.executable: {
                "interpreter": sys.executable,
                "ok": True,
                "version": "4.1.0",
                "package_location": "/fake/site-packages/fractalpus/__init__.py",
                "is_site_packages": True,
                "error": "",
            }
        },
    )

    current_sha = {"value": "a" * 40}
    harness = _install_real_cli_io_harness(
        tmp_path,
        monkeypatch,
        home_dir=home_dir,
        commit_sha=lambda: current_sha["value"],
    )

    def _run_step(*, force: bool = False) -> dict[str, Any]:
        argv = [
            "--repo", str(repo),
            "--repo-root", str(repo),
            "--plugins-dir", str(plugins_dir),
            "--from-github",
            "--ref", "main",
            "--mode", "copy",
            "--json",
            "--skip-cul-binaries",
            "--skip-native-binaries",
        ]
        if force:
            argv.append("--force")
        rc = upgrade_cmd.cmd_upgrade(_parse_upgrade_args(argv, home_dir=home_dir))
        out = capsys.readouterr().out
        assert rc == 0, out
        return json.loads(out)

    p1 = _run_step(force=False)
    assert p1["pip"]["force_reinstall"] is True
    assert "--force-reinstall" in harness["pip_calls"][0]
    receipt1 = read_activation_receipt(repo_root=repo, plugins_dir=plugins_dir)
    assert receipt1 is not None and receipt1["activated_commit_sha"] == "a" * 40

    p2 = _run_step(force=False)
    assert p2["pip"]["force_reinstall"] is False
    assert "--force-reinstall" not in harness["pip_calls"][1]

    p3 = _run_step(force=True)
    assert p3["pip"]["force_reinstall"] is True
    assert "--force-reinstall" in harness["pip_calls"][2]

    current_sha["value"] = "b" * 40
    p4 = _run_step(force=False)
    assert p4["pip"]["force_reinstall"] is True
    assert "--force-reinstall" in harness["pip_calls"][3]
    receipt4 = read_activation_receipt(repo_root=repo, plugins_dir=plugins_dir)
    assert receipt4 is not None and receipt4["activated_commit_sha"] == "b" * 40
    assert ["--force-reinstall" in cmd for cmd in harness["pip_calls"]] == [True, False, True, True]

