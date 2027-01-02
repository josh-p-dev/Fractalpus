"""Behavioral parity, cold-import, symbol-parity, and monkeypatch-forwarding tests for SING-30B (#9828)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from fractalpus.release_train import compat_cells, compat_shim

REPO_ROOT = Path(__file__).resolve().parent.parent
SHIM_PATH = REPO_ROOT / "fractalpus" / "release_train" / "compat_shim.py"
CELLS_DIR = REPO_ROOT / "fractalpus" / "release_train" / "compat_cells"


def test_facade_loc_under_1000_and_cells_exist() -> None:
    shim_loc = len(SHIM_PATH.read_text(encoding="utf-8").splitlines())
    assert shim_loc <= 1000, f"compat_shim.py is {shim_loc} LOC (must be <= 1000)"
    assert (CELLS_DIR / "__init__.py").is_file()
    for cell_name in (
        "lock_and_fs.py",
        "canary_and_gates.py",
        "controller_phases.py",
        "controller_runner.py",
        "status_collector.py",
    ):
        assert (CELLS_DIR / cell_name).is_file()


def test_cold_import_isolated_and_zero_circular_imports() -> None:
    import ast

    # 1. Verify no cell module imports compat_shim (zero upward/circular coupling).
    for cell in compat_cells.__all__:
        cell_path = CELLS_DIR / f"{cell}.py"
        tree = ast.parse(cell_path.read_text(encoding="utf-8"), filename=str(cell_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "compat_shim" not in alias.name, f"{cell} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert "compat_shim" not in node.module, f"{cell} imports from {node.module}"

    # 2. Verify cold isolated import of facade and all cells succeeds from worktree.
    repo_str = repr(str(REPO_ROOT))
    cell_imports = "; ".join(
        f"import fractalpus.release_train.compat_cells.{cell}"
        for cell in compat_cells.__all__
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                f"import sys; sys.path.insert(0, {repo_str}); "
                "import fractalpus.release_train.compat_shim as m; "
                f"{cell_imports}; "
                "print(len(dir(m)))"
            ),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert int(proc.stdout.strip()) > 50


def test_symbol_parity_with_origin_main() -> None:
    proc = subprocess.run(
        ["git", "show", "origin/main:fractalpus/release_train/compat_shim.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    import ast

    tree = ast.parse(proc.stdout)
    expected_symbols: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            expected_symbols.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    expected_symbols.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            expected_symbols.add(node.target.id)

    missing = sorted(sym for sym in expected_symbols if not hasattr(compat_shim, sym))
    assert not missing, f"Missing symbols on compat_shim facade: {missing}"


def test_lock_and_fs_behavior_real_files(tmp_path: Path) -> None:
    target = tmp_path / "data.txt"
    compat_shim._atomic_write_text(target, "hello\n")
    assert target.read_text(encoding="utf-8") == "hello\n"
    assert compat_shim._sha256_file(target) == hashlib.sha256(b"hello\n").hexdigest()

    meta = tmp_path / "release_train.lock.meta"
    meta.write_text(
        json.dumps(
            {
                "pid": 2_147_483_647,
                "thread_id": 1,
                "holder_caller": "unit-test",
                "acquired_utc": "2027-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    diag = compat_shim._format_release_train_lock_holder(meta)
    assert "[stale: dead_pid]" in diag
    assert "unit-test" in diag

    ops = tmp_path / "ops"
    with compat_shim.release_train_lock(ops, timeout_s=1.0, holder_caller="sing30b") as lp:
        assert lp.name == "release_train.lock"
        recorded = json.loads((ops / "release_train.lock.meta").read_text(encoding="utf-8"))
        assert recorded["holder_caller"] == "sing30b"

    wheel = tmp_path / "demo-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as zf:
        zf.writestr("demo-1.0.0.dist-info/METADATA", "Name: demo\nVersion: 1.0.0\n")
    compat_shim._verify_wheel_zero_runtime_deps(wheel)

    bad_wheel = tmp_path / "bad-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(bad_wheel, "w") as zf:
        zf.writestr(
            "bad-1.0.0.dist-info/METADATA",
            "Name: bad\nVersion: 1.0.0\nRequires-Dist: requests>=2.0\n",
        )
    with pytest.raises(RuntimeError, match="non-extra runtime dependencies"):
        compat_shim._verify_wheel_zero_runtime_deps(bad_wheel)


def test_canary_env_and_controller_public_behavior(tmp_path: Path) -> None:
    venv_dir = tmp_path / "venv"
    bin_dir = venv_dir / "bin"
    home_dir = tmp_path / "home"
    env = compat_shim._build_canary_env(
        venv_dir,
        bin_dir,
        home_dir,
        base_env={
            "PATH": str(tmp_path),
            "CONDA_PREFIX": str(tmp_path / "conda"),
            "PYTHONPATH": str(tmp_path / "host"),
        },
    )
    assert "CONDA_PREFIX" not in env
    assert "PYTHONPATH" not in env
    assert env["VIRTUAL_ENV"] == str(venv_dir)
    assert env["PYTHONNOUSERSITE"] == "1"

    # Real SHA-256 verification path through _verify_publish_gates (no mocking)
    dist = tmp_path / "dist"
    dist.mkdir()
    whl = dist / "fractalpus-1.2.3-py3-none-any.whl"
    whl_bytes = b"abc"
    whl.write_bytes(whl_bytes)
    real_digest = hashlib.sha256(whl_bytes).hexdigest()
    (dist / "SHA256SUMS.txt").write_text(f"{real_digest}  {whl.name}\n", encoding="utf-8")
    (dist / "fractalpus-1.2.3-provenance.json").write_text(
        json.dumps({"predicate": {"receipts": {"canary_passed": True}}}),
        encoding="utf-8",
    )
    cfg = compat_shim.ReleaseTrainConfig(
        version="1.2.3",
        repo_root=tmp_path,
        dist_dir=dist,
        skip_canary=True,
    )
    ctrl = compat_shim.ReleaseTrainController(cfg)
    ctrl._verify_publish_gates()

    # Mismatched digest fails closed
    (dist / "SHA256SUMS.txt").write_text(f"{'0' * 64}  {whl.name}\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        ctrl._verify_publish_gates()

    # Verify public-API forwarding for run_organ_wiring_preflight on publish_tag
    (dist / "SHA256SUMS.txt").write_text(f"{real_digest}  {whl.name}\n", encoding="utf-8")
    cfg_live = compat_shim.ReleaseTrainConfig(
        version="1.2.3",
        repo_root=tmp_path,
        dist_dir=dist,
        dry_run=False,
        skip_canary=True,
    )
    ctrl_live = compat_shim.ReleaseTrainController(
        cfg_live,
        runner=lambda cmd, cwd: compat_shim.CommandResult(returncode=0, stdout="", stderr=""),
    )
    with mock.patch(
        "fractalpus.release_train.compat_shim.run_organ_wiring_preflight",
        return_value={"ok": True, "reason": "ok"},
    ) as patched:
        out = ctrl_live.publish_tag()
        assert out == {"dry_run": False, "tag": "v1.2.3", "pushed": True}
        patched.assert_called_once()


def test_controller_dry_run_plan_and_cli_exit(capsys: pytest.CaptureFixture[str]) -> None:
    cfg = compat_shim.ReleaseTrainConfig(version="2.0.0", dry_run=True)
    plan = compat_shim.ReleaseTrainController(cfg).dry_run_plan()
    assert plan["mutates_state"] is False
    assert plan["order"] == [
        "cut_branch",
        "sync_versions",
        "build_and_attest",
        "run_cold_canary",
        "publish_tag",
    ]
    rc = compat_shim.main(["--version", "2.0.0", "--dry-run", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["version"] == "2.0.0"
