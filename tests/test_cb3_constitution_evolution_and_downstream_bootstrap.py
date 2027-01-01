"""Behavioral tests for #8308: constitution_kernel URIs, baseline manifest, immutable kernel guard & downstream bootstrap."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.autopilot.subsystems.constitution_evolve import (
    DEFAULT_CORTEX_HISTORY_REL,
    DEFAULT_EVOLUTION_RECEIPT_REL,
    enforce_immutable_kernel_guard,
    evaluate_evolution_roi,
    is_immutable_kernel_target,
    rollback_cortex_evolution,
    run_constitution_evolve_tick,
)
from fractalpus.smartscripts.constitution_kernel import (
    DEFAULT_MANIFEST_REL,
    PORTAL_URI_ALIASES,
    PORTAL_URIS,
    persist_baseline_manifest,
    resolve_portal_uri,
)
from fractalpus.smartscripts.project_bootstrap import (
    DOWNSTREAM_EVOLUTION_CONFIG_FILENAME,
    READ_ONLY_CONSTITUTION_REFS,
    ensure_project_smartscripts,
)


def test_constitution_kernel_uri_fix_and_baseline_manifest(tmp_path: Path) -> None:
    """Canonical PORTAL_URIS use depot://constitution/constitution-*, short aliases resolve, and baseline manifest persists atomically."""
    assert PORTAL_URIS == {
        "review": "depot://constitution/constitution-review",
        "drift": "depot://constitution/constitution-drift",
        "amend": "depot://constitution/constitution-amend",
        "evolve": "depot://constitution/constitution-evolve",
    }
    for key, canonical in PORTAL_URIS.items():
        short_uri = f"depot://constitution/{key}"
        assert PORTAL_URI_ALIASES[short_uri] == canonical
        assert resolve_portal_uri(key) == canonical
        assert resolve_portal_uri(short_uri) == canonical
        assert resolve_portal_uri(canonical) == canonical

    with pytest.raises(ValueError, match="Unknown constitution portal URI"):
        resolve_portal_uri("depot://constitution/nonexistent")

    sample_manifest = {
        "schema_version": "substrate_manifest.v1",
        "entries": [{"path": "docs/DOCTRINE.json", "sha256": "abc123"}],
    }
    manifest_path = persist_baseline_manifest(tmp_path, sample_manifest)
    assert manifest_path == tmp_path / DEFAULT_MANIFEST_REL
    assert manifest_path.is_file()
    loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert loaded == sample_manifest


def test_constitution_evolve_blocks_immutable_kernel_targets(tmp_path: Path) -> None:
    """Fail-closed guard blocks mutations to security/, hooks/guards/, 5 Hard Safety Walls, Honesty Ladder & consent gates."""
    protected_targets = [
        "fractalpus/security/github_airlock_gate.py",
        "fractalpus/security/new_gate.py",
        "hooks/guards/l1_exec_guard.py",
        "docs/5_hard_safety_walls.md",
        "pcp/honesty_ladder.md",
        "fractalpus/consent_gates/approve.py",
        "",
    ]
    for target in protected_targets:
        assert is_immutable_kernel_target(target) is True

    assert is_immutable_kernel_target("fractalpus/smartscripts/cortex_helper.py") is False
    guard_blocked = enforce_immutable_kernel_guard(
        ["fractalpus/security/github_airlock_gate.py", "fractalpus/cortex.py"]
    )
    assert guard_blocked["allowed"] is False
    assert guard_blocked["blocked_targets"] == ["fractalpus/security/github_airlock_gate.py"]

    tick_blocked = run_constitution_evolve_tick(
        tmp_path,
        config={"mutation_targets": ["hooks/guards/block_direct_main.py"]},
    )
    assert tick_blocked["status"] == "blocked"
    assert tick_blocked["reason"] == "immutable_safety_kernel_protected"
    receipt_path = tmp_path / DEFAULT_EVOLUTION_RECEIPT_REL
    assert receipt_path.is_file()
    assert json.loads(receipt_path.read_text(encoding="utf-8"))["status"] == "blocked"

    # ROI shadow check
    assert evaluate_evolution_roi(token_budget_delta=0, measured_savings_ratio=0.0)["roi_verified"] is True
    assert evaluate_evolution_roi(token_budget_delta=-120, measured_savings_ratio=0.5)["roi_verified"] is True
    assert evaluate_evolution_roi(token_budget_delta=50, measured_savings_ratio=2.5)["roi_verified"] is True
    assert evaluate_evolution_roi(token_budget_delta=50, measured_savings_ratio=1.2)["roi_verified"] is False

    tick_rejected = run_constitution_evolve_tick(
        tmp_path,
        config={"token_budget_delta": 100, "measured_savings_ratio": 1.1},
    )
    assert tick_rejected["status"] == "rejected_roi"

    # Versioned rollback for valid cortex evolution
    history_path = tmp_path / DEFAULT_CORTEX_HISTORY_REL
    history_path.parent.mkdir(parents=True, exist_ok=True)
    history_path.write_text(
        json.dumps(
            {
                "versions": [
                    {
                        "version_id": "v1-cortex",
                        "sha256": "deadbeef",
                        "targets": ["fractalpus/cortex_note.py"],
                    },
                    {
                        "version_id": "v2-illegal",
                        "sha256": "badc0de",
                        "targets": ["fractalpus/security/github_airlock_gate.py"],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    rb_ok = rollback_cortex_evolution(tmp_path, "v1-cortex")
    assert rb_ok["ok"] is True
    assert rb_ok["status"] == "rolled_back"
    assert rb_ok["restored_sha256"] == "deadbeef"

    rb_bad = rollback_cortex_evolution(tmp_path, "v2-illegal")
    assert rb_bad["ok"] is False
    assert rb_bad["reason"] == "immutable_safety_kernel_protected"


def test_project_bootstrap_seeds_downstream_evolution_packs(tmp_path: Path) -> None:
    """project_bootstrap seeds read-only depot://constitution/constitution-* refs inside local .ops/ only."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    result = ensure_project_smartscripts(tmp_path, force=True)
    assert result["status"] == "seeded"
    assert tuple(result["constitution_refs"]) == READ_ONLY_CONSTITUTION_REFS

    cfg_path = tmp_path / ".ops" / DOWNSTREAM_EVOLUTION_CONFIG_FILENAME
    assert cfg_path.is_file()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg["read_only"] is True
    assert cfg["scope"] == "local_ops_only"
    assert cfg["domain_ip_public_leakage_allowed"] is False
    assert cfg["immutable_safety_kernel_protected"] is True
    assert tuple(cfg["constitution_refs"]) == READ_ONLY_CONSTITUTION_REFS
