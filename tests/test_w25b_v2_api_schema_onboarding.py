"""Tests for v2 public API contract, v1->v2 schema migration, schema validation, and quick_onboard."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
SCHEMA_PATH = REPO_ROOT / "fractalpus.config.schema.json"
QUICK_ONBOARD_PATH = SCRIPTS_DIR / "quick_onboard.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


try:
    from scripts._sibling_loader import load_sibling_module
except ModuleNotFoundError:
    import importlib.util as _importlib_util

    _helper_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    _spec = _importlib_util.spec_from_file_location("_sibling_loader_fallback", _helper_path)
    assert _spec is not None and _spec.loader is not None
    _mod = _importlib_util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    load_sibling_module = _mod.load_sibling_module


def _load_quick_onboard() -> Any:
    if not QUICK_ONBOARD_PATH.is_file():
        pytest.skip("scripts/quick_onboard.py not present yet")
    return load_sibling_module(
        QUICK_ONBOARD_PATH.stem,
        base_dir=QUICK_ONBOARD_PATH.parent,
    )


# ---------------------------------------------------------------------------
# 1. scripts/quick_onboard.py unit & CLI tests
# ---------------------------------------------------------------------------


def test_quick_onboard_helium_eco_defaults_and_airgap(tmp_path: Path) -> None:
    qo = _load_quick_onboard()
    repo = tmp_path / "repo_eco"
    repo.mkdir()

    report = qo.quick_onboard_repo(repo, airgap=True, target_schema="2.0")
    assert report["ok"] is True

    cfg_path = repo / ".ops" / "fractalpus.json"
    assert cfg_path.is_file()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    models = cfg.get("models", {})
    assert models.get("l0") == "gemini-helium-medium"
    assert models.get("l1") == "gemini-helium-medium"
    assert models.get("l2") == "gemini-helium-medium"
    for tier in ("worker", "subagent"):
        if tier in models:
            assert models[tier] == "gemini-helium-low"

    assert cfg.get("privacy", {}).get("airgap_mode") is True


def test_quick_onboard_dry_run_writes_nothing(tmp_path: Path) -> None:
    qo = _load_quick_onboard()
    repo = tmp_path / "repo_dry"
    repo.mkdir()

    qo.quick_onboard_repo(repo, dry_run=True)
    assert not (repo / ".ops").exists()


def test_quick_onboard_init_git(tmp_path: Path) -> None:
    qo = _load_quick_onboard()
    repo = tmp_path / "repo_git"
    repo.mkdir()

    qo.quick_onboard_repo(repo, init_git=True)
    assert (repo / ".git").is_dir()


def test_quick_onboard_idempotent_preserves_user_overrides(tmp_path: Path) -> None:
    qo = _load_quick_onboard()
    repo = tmp_path / "repo_idempotent"
    repo.mkdir()
    ops = repo / ".ops"
    ops.mkdir()
    cfg_path = ops / "fractalpus.json"
    cfg_path.write_text(
        json.dumps({"schema_version": "2.0", "org_name": "CustomOrg"}, indent=2),
        encoding="utf-8",
    )

    qo.quick_onboard_repo(repo, target_schema="2.0")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg["org_name"] == "CustomOrg"


def test_quick_onboard_cross_platform_and_zero_secrets(tmp_path: Path) -> None:
    qo = _load_quick_onboard()
    repo = tmp_path / "repo_clean"
    repo.mkdir()

    qo.quick_onboard_repo(repo, target_schema="2.0")
    username = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    for file_path in repo.rglob("*"):
        if file_path.is_file() and ".git" not in file_path.parts:
            text = file_path.read_text(encoding="utf-8", errors="ignore")
            assert "C:\\Users\\" not in text
            assert "/Users/" not in text
            if username and len(username) > 2:
                assert username not in text


def test_quick_onboard_cold_start_benchmark(tmp_path: Path) -> None:
    qo = _load_quick_onboard()
    repo = tmp_path / "repo_bench"
    repo.mkdir()

    report = qo.quick_onboard_repo(repo, target_schema="2.0")
    elapsed_ms = report.elapsed_ms if hasattr(report, "elapsed_ms") else report["elapsed_ms"]
    ok = report.ok if hasattr(report, "ok") else report["ok"]
    doctor_ok = report.doctor_ok if hasattr(report, "doctor_ok") else report["doctor_ok"]

    assert ok is True
    assert doctor_ok is True
    assert elapsed_ms < 30000


def test_quick_onboard_cli_json(tmp_path: Path) -> None:
    _load_quick_onboard()
    repo = tmp_path / "repo_cli"
    repo.mkdir()

    proc = subprocess.run(
        [
            sys.executable,
            str(QUICK_ONBOARD_PATH),
            "--repo",
            str(repo),
            "--airgap",
            "--target-schema",
            "1.0",
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload.get("ok") is True


# ---------------------------------------------------------------------------
# 2. Public API contract freeze
# ---------------------------------------------------------------------------


def test_public_api_contract_freeze() -> None:
    public_api = pytest.importorskip("fractalpus.public_api")

    assert public_api.API_VERSION == "2.0"
    expected_symbols = {
        "API_VERSION",
        "PUBLIC_API_SYMBOLS",
        "OrgHealthSnapshot",
        "MigrationReport",
        "OnboardingReport",
        "FractalpusOrg",
        "quick_onboard",
        "migrate_repo_schema",
    }
    assert expected_symbols.issubset(set(public_api.PUBLIC_API_SYMBOLS.keys()))
    assert hasattr(public_api.FractalpusOrg, "export_api_manifest")

    org = public_api.FractalpusOrg(REPO_ROOT)
    manifest = org.export_api_manifest()
    assert manifest["api_version"] == "2.0"
    assert set(manifest["symbols"].keys()) == set(public_api.PUBLIC_API_SYMBOLS.keys())


# ---------------------------------------------------------------------------
# 3. v1.0 -> v2.0 idempotent migration + byte-for-byte rollback
# ---------------------------------------------------------------------------


def test_v1_to_v2_migration_idempotent_and_rollback(tmp_path: Path) -> None:
    migrations = pytest.importorskip("scripts.migrations")
    if not hasattr(migrations, "migrate_to_v2") or not hasattr(migrations, "rollback_migration"):
        pytest.skip("migrate_to_v2 / rollback_migration not available in scripts.migrations")

    repo = tmp_path / "repo_mig"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    cfg_path = ops / "fractalpus.json"
    v1_bytes = b'{\n  "schema_version": "1.0",\n  "org_name": "TestOrg"\n}\n'
    cfg_path.write_bytes(v1_bytes)

    # First migration: v1.0 -> v2.0
    res1 = migrations.migrate_to_v2(repo)
    assert res1["ok"] is True
    assert res1["changed"] is True
    assert res1["to_schema"] == "2.0"
    backup_path = ops / "fractalpus.json.v1.bak"
    assert backup_path.is_file()
    assert backup_path.read_bytes() == v1_bytes

    migrated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert migrated_cfg["schema_version"] == "2.0"
    assert migrated_cfg["org_name"] == "TestOrg"

    # Second migration: idempotent
    res2 = migrations.migrate_to_v2(repo)
    assert res2["ok"] is True
    assert res2["changed"] is False
    assert res2["status"] == "already_v2"

    # Rollback: byte-for-byte restore
    rb = migrations.rollback_migration(repo)
    assert rb["ok"] is True
    assert rb["rolled_back"] is True
    assert cfg_path.read_bytes() == v1_bytes


# ---------------------------------------------------------------------------
# 4. fractalpus.config.schema.json validation for 1.0 and 2.0
# ---------------------------------------------------------------------------


def test_config_schema_supports_v1_and_v2() -> None:
    assert SCHEMA_PATH.is_file()
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    schema_ver_prop = schema["properties"]["schema_version"]
    assert schema_ver_prop["default"] == "1.0"

    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(instance={"schema_version": "1.0", "org_name": "Test"}, schema=schema)
    jsonschema.validate(instance={"schema_version": "2.0", "org_name": "Test"}, schema=schema)
