"""Isolated pytest suite for scripts/live_activation_verify.py."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "live_activation_verify.py"

CANARY_OK = (
    f'{sys.executable} -c "'
    "import json, os; "
    "print(json.dumps({'canary_token': os.environ.get('FRACTALPUS_CANARY_TOKEN', ''), 'ok': True}))"
    '"'
)
CANARY_FAIL = f'{sys.executable} -c "import sys; sys.exit(2)"'
CANARY_NO_TOKEN = f'{sys.executable} -c "print(\'canary ok\')"'
CANARY_WRONG_TOKEN = (
    f'{sys.executable} -c "'
    "import json; "
    "print(json.dumps({'canary_token': 'forged-wrong-token', 'ok': True}))"
    '"'
)


def _canary_with_file(file_path: Path) -> str:
    escaped = str(file_path).replace("\\", "\\\\")
    return (
        f'{sys.executable} -c "'
        "import json, os; "
        f"print(json.dumps({{'canary_token': os.environ.get('FRACTALPUS_CANARY_TOKEN', ''), "
        f"'fractalpus_file': '{escaped}', 'ok': True}}))"
        '"'
    )


REQUIRED_TOP_LEVEL_KEYS = {
    "schema_version",
    "timestamp_utc",
    "commit_sha",
    "ref",
    "repo_root",
    "runtime_root",
    "plugin_dir",
    "checked_files",
    "matched_files",
    "files",
    "canary",
    "activated_live",
    "failure_reasons",
    "failure_categories",
    "binding",
}

REQUIRED_BINDING_KEYS = {
    "commit_sha",
    "loaded_module_sha256",
    "user_config_sha256",
    "worker_generation",
    "canary_token",
}

REQUIRED_FILE_KEYS = {
    "path",
    "repo_sha256",
    "runtime_sha256",
    "plugin_sha256",
    "status",
    "details",
}

REQUIRED_CANARY_KEYS = {
    "cmd",
    "exit_code",
    "passed",
    "duration_ms",
    "stdout_tail",
    "stderr_tail",
    "observed_token",
    "binding_verified",
}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _init_fixture_env(
    tmp_path: Path,
    files: dict[str, bytes] | None = None,
) -> tuple[Path, Path, Path, str]:
    """Create isolated git repo (core.autocrlf=false), fake runtime_root, and fake plugin_dir."""
    if files is None:
        files = {
            "fractalpus/__init__.py": b"__version__ = '0.1.0'\n",
            "scripts/sample.py": b"print('hello')\n",
        }

    repo = tmp_path / "repo"
    runtime_root = tmp_path / "runtime"
    plugin_dir = tmp_path / "plugin"
    repo.mkdir()
    runtime_root.mkdir()
    plugin_dir.mkdir()

    _git(repo, "init")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    for rel, content in files.items():
        _write_bytes(repo / rel, content)
        _write_bytes(runtime_root / rel, content)
        _write_bytes(plugin_dir / rel, content)

    if not (plugin_dir / "hooks").exists():
        (plugin_dir / "hooks").mkdir(parents=True, exist_ok=True)
    if not (plugin_dir / "hooks.json").exists():
        _write_bytes(plugin_dir / "hooks.json", b'{"hooks": {}}\n')

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    commit_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, runtime_root, plugin_dir, commit_sha


def _run_verifier(
    *,
    repo: Path,
    runtime_root: Path,
    plugin_dir: Path,
    out_path: Path | None,
    ref: str = "HEAD",
    canary_cmd: str = CANARY_OK,
    user_config: Path | None = None,
    site_packages: Path | None = None,
    worker_generation: str | None = None,
    canary_token: str | None = None,
    extra_args: list[str] | None = None,
    use_json_stdout: bool = False,
    cwd: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    base_dir = out_path.parent if out_path is not None else repo.parent
    if user_config is None:
        user_config = base_dir / "_isolated_user_config.json"
        if not user_config.exists():
            _write_bytes(user_config, b'{"models": {"l0": "test-model"}}\n')

    if site_packages is None:
        site_packages = base_dir / "_empty_sp"
        site_packages.mkdir(parents=True, exist_ok=True)

    cmd = [
        sys.executable,
        str(SCRIPT),
        "--repo-root",
        str(repo),
        "--runtime-root",
        str(runtime_root),
        "--plugin-dir",
        str(plugin_dir),
        "--ref",
        ref,
        "--canary-cmd",
        canary_cmd,
        "--user-config",
        str(user_config),
        "--site-packages",
        str(site_packages),
    ]
    if out_path is not None:
        cmd.extend(["--out", str(out_path)])
    if worker_generation is not None:
        cmd.extend(["--worker-generation", worker_generation])
    if canary_token is not None:
        cmd.extend(["--canary-token", canary_token])
    if use_json_stdout:
        cmd.append("--json")
    if extra_args:
        cmd.extend(extra_args)

    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(cwd) if cwd else None)
    if out_path is not None:
        assert out_path.is_file(), f"Receipt file not written: {out_path}\nstderr: {proc.stderr}"
        receipt = json.loads(out_path.read_text(encoding="utf-8"))
        if use_json_stdout:
            stdout_receipt = json.loads(proc.stdout)
            assert stdout_receipt == receipt
    else:
        receipt = json.loads(proc.stdout)
    return proc, receipt


def _assert_receipt_schema(receipt: dict[str, Any]) -> None:
    assert REQUIRED_TOP_LEVEL_KEYS.issubset(receipt.keys())
    assert receipt["schema_version"] == "1.0"
    assert isinstance(receipt["timestamp_utc"], str) and receipt["timestamp_utc"]
    assert isinstance(receipt["files"], list)
    assert isinstance(receipt["failure_reasons"], list)
    assert isinstance(receipt["failure_categories"], list)
    assert isinstance(receipt["activated_live"], bool)
    assert isinstance(receipt["canary"], dict)
    assert REQUIRED_CANARY_KEYS.issubset(receipt["canary"].keys())
    assert isinstance(receipt["binding"], dict)
    assert REQUIRED_BINDING_KEYS.issubset(receipt["binding"].keys())
    for entry in receipt["files"]:
        assert REQUIRED_FILE_KEYS.issubset(entry.keys())


def test_full_three_way_match_and_passing_canary(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, commit_sha = _init_fixture_env(tmp_path)
    out_path = tmp_path / "receipts" / "ACTIVATION_RECEIPT.json"

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=out_path,
        canary_cmd=CANARY_OK,
        worker_generation="gen-42",
        canary_token="tok-abc-123",
        use_json_stdout=True,
    )

    assert proc.returncode == 0
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is True
    assert receipt["commit_sha"] == commit_sha
    assert receipt["ref"] == "HEAD"
    assert receipt["checked_files"] == 2
    assert receipt["matched_files"] == 2
    assert receipt["failure_reasons"] == []
    assert receipt["failure_categories"] == []
    assert receipt["canary"]["passed"] is True
    assert receipt["canary"]["exit_code"] == 0
    assert receipt["canary"]["binding_verified"] is True
    assert receipt["canary"]["observed_token"] == "tok-abc-123"
    assert receipt["binding"]["commit_sha"] == commit_sha
    assert receipt["binding"]["worker_generation"] == "gen-42"
    assert receipt["binding"]["canary_token"] == "tok-abc-123"
    assert receipt["canary"]["observed_token"] == receipt["binding"]["canary_token"]
    assert all(f["status"] == "matched" for f in receipt["files"])


def test_json_without_out_does_not_write_file(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, commit_sha = _init_fixture_env(tmp_path)
    run_cwd = tmp_path / "clean_cwd"
    run_cwd.mkdir()

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=None,
        canary_cmd=CANARY_OK,
        use_json_stdout=True,
        cwd=run_cwd,
    )

    assert proc.returncode == 0
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is True
    assert receipt["commit_sha"] == commit_sha
    assert not (run_cwd / "ACTIVATION_RECEIPT.json").exists()


def test_wheel_exemption_removed_fails_closed(tmp_path: Path) -> None:
    files = {
        "fractalpus/__init__.py": b"__version__ = '0.1.0'\n",
        "scripts/sample.py": b"print('hello')\n",
    }
    repo = tmp_path / "repo"
    runtime_root = tmp_path / "site-packages"
    plugin_dir = tmp_path / "plugin"
    repo.mkdir()
    runtime_root.mkdir()
    plugin_dir.mkdir()

    _git(repo, "init")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    for rel, content in files.items():
        _write_bytes(repo / rel, content)
        _write_bytes(plugin_dir / rel, content)
        if rel != "scripts/sample.py":
            _write_bytes(runtime_root / rel, content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    entry = next(f for f in receipt["files"] if f["path"] == "scripts/sample.py")
    assert entry["status"] == "missing_runtime"
    assert entry["runtime_sha256"] is None


def test_deleted_file_stale_on_disk_fails_closed(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(
        tmp_path,
        files={
            "fractalpus/__init__.py": b"__version__ = '0.1.0'\n",
            "scripts/old.py": b"print('old')\n",
        },
    )
    (repo / "scripts/old.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "delete old script")

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    entry = next(f for f in receipt["files"] if f["path"] == "scripts/old.py")
    assert entry["status"] == "stale_deleted_file"


def test_deleted_file_absent_from_runtime_and_plugin_passes(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(
        tmp_path,
        files={
            "fractalpus/__init__.py": b"__version__ = '0.1.0'\n",
            "scripts/old.py": b"print('old')\n",
        },
    )
    (repo / "scripts/old.py").unlink()
    (runtime_root / "scripts/old.py").unlink()
    (plugin_dir / "scripts/old.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "delete old script")

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 0
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is True
    entry = next(f for f in receipt["files"] if f["path"] == "scripts/old.py")
    assert entry["status"] == "deleted_absent"


def test_namespace_shadow_detected_fails_closed(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    fake_sp = tmp_path / "fake_site_packages"
    (fake_sp / "fractalpus").mkdir(parents=True)
    _write_bytes(fake_sp / "__editable___fractalpus_1_5_3_finder.py", b"# editable finder\n")

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
        site_packages=fake_sp,
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert "namespace_shadow_detected" in receipt["failure_categories"]


def test_stale_plugin_hooks_negative_control(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(
        tmp_path,
        files={
            "fractalpus/__init__.py": b"__version__ = '0.1.0'\n",
            "hooks/pre_commit.py": b"print('hook v1')\n",
        },
    )
    _write_bytes(plugin_dir / "hooks/pre_commit.py", b"print('hook stale')\n")

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert "stale_plugin_hooks" in receipt["failure_categories"]


def test_stale_editable_runtime_negative_control(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    _write_bytes(runtime_root / "scripts/sample.py", b"print('stale runtime')\n")

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert "stale_editable_runtime" in receipt["failure_categories"]


def test_canary_wrong_runtime_root_fails_closed(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    other_root = tmp_path / "other_runtime"
    other_file = other_root / "fractalpus" / "__init__.py"
    _write_bytes(other_file, b"__version__ = '0.0.1'\n")

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
        canary_cmd=_canary_with_file(other_file),
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert "wrong_verifier_root" in receipt["failure_categories"]


def test_canary_dropped_token_fails_closed(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
        canary_cmd=CANARY_NO_TOKEN,
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert receipt["canary"]["binding_verified"] is False


def test_canary_forged_token_fails_closed(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
        canary_cmd=CANARY_WRONG_TOKEN,
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert receipt["canary"]["binding_verified"] is False


def test_stale_plugin_file(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    target = "fractalpus/__init__.py"
    _write_bytes(plugin_dir / target, b"__version__ = '0.1.1'\n")

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    entry = next(f for f in receipt["files"] if f["path"] == target)
    assert entry["status"] == "stale_plugin"
    assert entry["repo_sha256"] != entry["plugin_sha256"]
    assert entry["repo_sha256"] == entry["runtime_sha256"]


def test_plugin_root_fallback_resolution_for_wheel_assets(tmp_path: Path) -> None:
    files = {
        "fractalpus/__init__.py": b"__version__ = '0.1.0'\n",
        "hooks.json": b'{"hooks": {"pre": []}}\n',
        "hooks/fractal_topology_guard.py": b"print('guard')\n",
    }
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path, files=files)
    # Move plugin assets inside site-packages/fractalpus/_plugin_root/ to simulate a wheel install.
    (runtime_root / "hooks.json").unlink()
    (runtime_root / "hooks/fractal_topology_guard.py").unlink()
    _write_bytes(runtime_root / "fractalpus/_plugin_root/hooks.json", files["hooks.json"])
    _write_bytes(
        runtime_root / "fractalpus/_plugin_root/hooks/fractal_topology_guard.py",
        files["hooks/fractal_topology_guard.py"],
    )

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 0
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is True
    assert all(f["status"] == "matched" for f in receipt["files"])


def test_missing_hook_surface_fails_closed(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    (plugin_dir / "hooks.json").unlink()

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert receipt["hook_surface"]["hooks_json_exists"] is False
    assert "missing_hook_surface" in receipt["failure_reasons"]
    assert "stale_plugin_hooks" in receipt["failure_categories"]



def test_user_config_valid_redacts_secret_sentinel(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    sentinel = "SENTINEL_SECRET_VALUE_98765"
    cfg_bytes = json.dumps(
        {"models": {"l0": "test-model"}, "JEV_API_KEY": sentinel}
    ).encode("utf-8")
    cfg_path = tmp_path / "user_config.json"
    _write_bytes(cfg_path, cfg_bytes)
    out_path = tmp_path / "ACTIVATION_RECEIPT.json"

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=out_path,
        user_config=cfg_path,
        use_json_stdout=True,
    )

    assert proc.returncode == 0
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is True
    uc = receipt["user_config"]
    assert uc["exists"] is True
    assert uc["schema_status"] == "valid"
    assert uc["sha256"] == hashlib.sha256(cfg_bytes).hexdigest()
    assert "models" in uc["non_secret_top_level_keys"]
    assert "JEV_API_KEY" not in uc["non_secret_top_level_keys"]

    raw_receipt = out_path.read_text(encoding="utf-8")
    assert sentinel not in raw_receipt
    assert sentinel not in proc.stdout
    assert sentinel not in proc.stderr


def test_user_config_invalid_json_fails_closed(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    cfg_path = tmp_path / "bad_json.json"
    _write_bytes(cfg_path, b"{not json")

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
        user_config=cfg_path,
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert receipt["user_config"]["schema_status"] == "invalid_json"


def test_user_config_bad_schema_fails_closed(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    cfg_path = tmp_path / "bad_schema.json"
    _write_bytes(cfg_path, b'["not", "an", "object"]')

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
        user_config=cfg_path,
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert receipt["user_config"]["schema_status"] == "schema_error"


def test_user_config_explicit_missing_fails_closed(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    cfg_path = tmp_path / "does_not_exist_config.json"

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
        user_config=cfg_path,
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert receipt["user_config"]["exists"] is False
    assert receipt["user_config"]["schema_status"] == "absent"


def test_stale_runtime_file(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    target = "scripts/sample.py"
    _write_bytes(runtime_root / target, b"print('hellX')\n")

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    entry = next(f for f in receipt["files"] if f["path"] == target)
    assert entry["status"] == "stale_runtime"
    assert entry["repo_sha256"] != entry["runtime_sha256"]
    assert entry["repo_sha256"] == entry["plugin_sha256"]


def test_missing_plugin_file(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    target = "fractalpus/__init__.py"
    (plugin_dir / target).unlink()

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    entry = next(f for f in receipt["files"] if f["path"] == target)
    assert entry["status"] == "missing_plugin"
    assert entry["plugin_sha256"] is None


def test_missing_runtime_file(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    target = "scripts/sample.py"
    (runtime_root / target).unlink()

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    entry = next(f for f in receipt["files"] if f["path"] == target)
    assert entry["status"] == "missing_runtime"
    assert entry["runtime_sha256"] is None


def test_failing_canary_command(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
        canary_cmd=CANARY_FAIL,
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert receipt["canary"]["passed"] is False
    assert receipt["canary"]["exit_code"] == 2


def test_empty_file_set_fails_closed(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(
        tmp_path,
        files={"README.md": b"# Docs only\n"},
    )

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert "empty_file_set" in receipt["failure_reasons"]


def test_invalid_git_ref_fails_closed(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
        ref="does-not-exist-xyz",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert any("invalid_git_ref" in r for r in receipt["failure_reasons"])


def test_stale_file_mutation_gate(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    target = "fractalpus/__init__.py"
    original = (repo / target).read_bytes()
    out_path = tmp_path / "ACTIVATION_RECEIPT.json"

    # Red: stale plugin file
    _write_bytes(plugin_dir / target, original + b"# stale\n")
    proc, receipt = _run_verifier(
        repo=repo, runtime_root=runtime_root, plugin_dir=plugin_dir, out_path=out_path
    )
    assert proc.returncode == 1
    assert receipt["activated_live"] is False

    # Green: synced to match
    _write_bytes(plugin_dir / target, original)
    proc, receipt = _run_verifier(
        repo=repo, runtime_root=runtime_root, plugin_dir=plugin_dir, out_path=out_path
    )
    assert proc.returncode == 0
    assert receipt["activated_live"] is True

    # Killed stale-file mutant: 1-byte mutation in plugin file
    mutated = original[:-1] + b"X"
    _write_bytes(plugin_dir / target, mutated)
    proc, receipt = _run_verifier(
        repo=repo, runtime_root=runtime_root, plugin_dir=plugin_dir, out_path=out_path
    )
    assert proc.returncode == 1
    assert receipt["activated_live"] is False
    assert any(f["path"] == target and f["status"] == "stale_plugin" for f in receipt["files"])

    # Restored green
    _write_bytes(plugin_dir / target, original)
    proc, receipt = _run_verifier(
        repo=repo, runtime_root=runtime_root, plugin_dir=plugin_dir, out_path=out_path
    )
    assert proc.returncode == 0
    assert receipt["activated_live"] is True


def test_crlf_vs_lf_mismatch_not_masked(tmp_path: Path) -> None:
    lf_bytes = b"line1\nline2\n"
    crlf_bytes = b"line1\r\nline2\r\n"
    target = "scripts/sample.py"

    repo, runtime_root, plugin_dir, _ = _init_fixture_env(
        tmp_path,
        files={target: lf_bytes},
    )
    # Write CRLF bytes to plugin while repo commit & runtime hold LF bytes
    _write_bytes(plugin_dir / target, crlf_bytes)

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    entry = next(f for f in receipt["files"] if f["path"] == target)
    assert entry["status"] == "stale_plugin"
    assert entry["repo_sha256"] != entry["plugin_sha256"]
    assert entry["repo_sha256"] == entry["runtime_sha256"]


def test_plugin_root_fallback_resolution_for_wheel_assets(tmp_path: Path) -> None:
    files = {
        "fractalpus/__init__.py": b"__version__ = '0.1.0'\n",
        "hooks.json": b'{"hooks": {"pre": []}}\n',
        "hooks/fractal_topology_guard.py": b"print('guard')\n",
    }
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path, files=files)
    # Move plugin assets inside site-packages/fractalpus/_plugin_root/ to simulate a wheel install.
    (runtime_root / "hooks.json").unlink()
    (runtime_root / "hooks/fractal_topology_guard.py").unlink()
    _write_bytes(runtime_root / "fractalpus/_plugin_root/hooks.json", files["hooks.json"])
    _write_bytes(
        runtime_root / "fractalpus/_plugin_root/hooks/fractal_topology_guard.py",
        files["hooks/fractal_topology_guard.py"],
    )

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 0
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is True
    assert all(f["status"] == "matched" for f in receipt["files"])


def test_missing_hook_surface_fails_closed(tmp_path: Path) -> None:
    repo, runtime_root, plugin_dir, _ = _init_fixture_env(tmp_path)
    (plugin_dir / "hooks.json").unlink()

    proc, receipt = _run_verifier(
        repo=repo,
        runtime_root=runtime_root,
        plugin_dir=plugin_dir,
        out_path=tmp_path / "ACTIVATION_RECEIPT.json",
    )

    assert proc.returncode == 1
    _assert_receipt_schema(receipt)
    assert receipt["activated_live"] is False
    assert receipt["hook_surface"]["hooks_json_exists"] is False
    assert "missing_hook_surface" in receipt["failure_reasons"]
    assert "stale_plugin_hooks" in receipt["failure_categories"]

