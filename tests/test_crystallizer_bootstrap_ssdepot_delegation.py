"""Tests for live smartscript_depot 0.4.0 delegation and sterile fallback.

Covers Lane P11-2 (#4941):
- `fractalpus.smartscripts.project_bootstrap.ensure_project_smartscripts`
- `fractalpus.autopilot.subsystems.smartscript_crystallizer.run_smartscript_crystallizer_tick`
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_HAS_SSDEPOT = importlib.util.find_spec("smartscript_depot") is not None

from fractalpus.autopilot.subsystems.smartscript_crystallizer import (
    run_smartscript_crystallizer_tick,
)
from fractalpus.smartscripts.project_bootstrap import (
    BOOTSTRAP_MARKER_FILENAME,
    ensure_project_smartscripts,
)


def _seed_sterile_python_repo(repo: Path) -> None:
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "sterile-demo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )


def _seed_crystallizer_repo(repo: Path) -> None:
    ops_dir = repo / ".ops"
    ss_dir = ops_dir / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "smartscripts": {
                    "auto_activate": True,
                    "federation_opt_in": True,
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    receipts = [
        {"skill_id": "py-lint", "status": "ok"},
        {"skill_id": "py-test", "status": "ok"},
        {"skill_id": "py-lint", "status": "ok"},
        {"skill_id": "py-test", "status": "ok"},
    ]
    (ss_dir / "exec_receipts.jsonl").write_text(
        "\n".join(json.dumps(r) for r in receipts) + "\n",
        encoding="utf-8",
    )


@pytest.mark.skipif(not _HAS_SSDEPOT, reason="optional smartscript-depot not installed")
def test_project_bootstrap_live_ssdepot_delegation_and_cached_noop(tmp_path: Path) -> None:
    from smartscript_depot import PackRegistry

    repo = tmp_path / "repo_bootstrap_live"
    _seed_sterile_python_repo(repo)

    first = ensure_project_smartscripts(repo)
    assert first["status"] == "seeded"
    assert first["cached"] is False
    assert first["calls_ssdepot"] is True
    assert isinstance(first["depot_version"], str) and first["depot_version"]
    assert first["seeded_packs"]

    certs = first["proof_certificates"]
    assert len(certs) == len(first["seeded_packs"])
    for cert in certs:
        assert cert["schema_version"] == "static_proof_certificate.v1"
        assert cert["verified"] is True
        assert cert["verdict"] == "ALIGNED"
        assert isinstance(cert["certificate_sha256"], str) and len(cert["certificate_sha256"]) == 64

    # Verify live PackRegistry discovery on the bootstrapped store directory.
    store_dir = repo / ".ops" / "smartscripts"
    registry = PackRegistry(include_defaults=False, discover_plugins=False)
    registry.register_root("project", store_dir)
    discovered = registry.list_packs()
    assert len(discovered) >= len(first["seeded_packs"])
    assert (store_dir / BOOTSTRAP_MARKER_FILENAME).is_file()

    # Repeat run must be an idempotent cached noop preserving ssdepot metadata.
    second = ensure_project_smartscripts(repo)
    assert second["status"] == "noop"
    assert second["cached"] is True
    assert second["calls_ssdepot"] is True
    assert second["depot_version"] == first["depot_version"]
    assert len(second["proof_certificates"]) == len(certs)


@pytest.mark.skipif(not _HAS_SSDEPOT, reason="optional smartscript-depot not installed")
def test_crystallizer_live_ssdepot_delegation_and_pack_registry(tmp_path: Path) -> None:
    from smartscript_depot import PackRegistry

    repo = tmp_path / "repo_crystallizer_live"
    depot_dir = tmp_path / "depot_packs"
    _seed_crystallizer_repo(repo)

    result = run_smartscript_crystallizer_tick(
        repo,
        config={
            "shadow_verify": False,
            "depot_packs_dir": str(depot_dir),
            "time_budget_ms": 450.0,
        },
    )
    assert result["status"] == "ok"
    assert result["calls_ssdepot"] is True
    assert isinstance(result["depot_version"], str) and result["depot_version"]
    assert result["composed_packs"]
    assert result["federated_packs"]
    assert result["static_proof_verified"] is True
    assert result["registry_roots"]

    certs = result["proof_certificates"]
    assert certs
    assert result["proof_certificate"] is not None
    for cert in certs:
        assert cert["schema_version"] == "static_proof_certificate.v1"
        assert cert["verified"] is True
        assert cert["verdict"] == "ALIGNED"
        assert isinstance(cert["certificate_sha256"], str) and len(cert["certificate_sha256"]) == 64

    # Verify live PackRegistry discovery on the federated Bucket-A depot directory.
    registry = PackRegistry(include_defaults=False, discover_plugins=False)
    registry.register_root("depot", depot_dir)
    discovered = registry.list_packs()
    assert len(discovered) >= len(result["federated_packs"])


def test_project_bootstrap_sterile_fallback_when_ssdepot_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo_bootstrap_fallback"
    _seed_sterile_python_repo(repo)

    monkeypatch.setitem(sys.modules, "smartscript_depot", None)
    monkeypatch.setitem(sys.modules, "fractalpus.bridges.ssdepot_v040_adapter", None)

    result = ensure_project_smartscripts(repo)
    assert result["status"] == "seeded"
    assert result["calls_ssdepot"] is False
    assert result["depot_version"] is None
    assert result["proof_certificates"] == []
    assert result["seeded_packs"]


def test_crystallizer_sterile_fallback_when_ssdepot_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo_crystallizer_fallback"
    depot_dir = tmp_path / "depot_packs_fallback"
    _seed_crystallizer_repo(repo)

    monkeypatch.setitem(sys.modules, "smartscript_depot", None)
    monkeypatch.setitem(sys.modules, "fractalpus.bridges.ssdepot_v040_adapter", None)

    result = run_smartscript_crystallizer_tick(
        repo,
        config={
            "shadow_verify": False,
            "depot_packs_dir": str(depot_dir),
            "time_budget_ms": 450.0,
        },
    )
    assert result["status"] == "ok"
    assert result["calls_ssdepot"] is False
    assert result["depot_version"] is None
    assert result["proof_certificates"] == []
    assert result["proof_certificate"] is None
    assert result["static_proof_verified"] is False
    assert result["composed_packs"]
    assert result["federated_packs"]
