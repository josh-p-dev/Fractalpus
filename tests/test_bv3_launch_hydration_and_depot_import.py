"""Behavioral and adversarial tests for BV-3 (#8266):
4-Tier Depot Auto-Import & Pre-Dispatch Launch Living Context Binding.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus.launch_cells import context_binding, single_dispatch
from fractalpus.depot import ssdepot_library_importer as importer


def _write_json(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _make_smartscript_payload(pack_id: str, version: str = "1.0.0", ability: str = "test") -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v2",
        "id": pack_id,
        "version": version,
        "ability": ability,
        "steps": [{"id": "s0", "kind": "det", "ref": "noop"}],
    }


def _seed_compiled_smartscripts(ops_dir: Path) -> None:
    sm_root = ops_dir / "smartscripts"
    _write_json(
        sm_root / "capability_index.json",
        {"skills": [{"skill_id": "demo_lint", "health_state": "healthy"}]},
    )
    _write_json(sm_root / "demo_lint" / "active.json", {"active_version": 1, "degraded": False})
    _write_json(
        sm_root / "demo_lint" / "v1.manifest.json",
        {"enabled": True, "degraded": False, "input_schema": [{"name": "target", "required": True}]},
    )


def _seed_living_issue(repo_root: Path, issue_num: int, payload: dict[str, Any]) -> Path:
    return _write_json(
        repo_root / ".ops" / "github_living_cache" / "issues" / f"{issue_num}.json",
        payload,
    )


class _DummyOB:
    def _is_coordinator_lane(self, norm_bus_lvl: str, role: str) -> bool:
        return norm_bus_lvl in {"l0", "l1", "l2"} or role in {"coordinator", "chief_of_staff"}


def test_tier1_discovers_library_and_excludes_consent_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    pack_ok = _write_json(
        tmp_path / "living-issue-author.smartscript.json",
        _make_smartscript_payload("library/living-issue-author", ability="author"),
    )
    consent_a = _write_json(tmp_path / "living-issue-author.smartscript.consent.json", {"consent": True})
    consent_b = _write_json(tmp_path / "extra.consent.json", {"consent": True})
    non_smartscript = _write_json(tmp_path / "notes.json", {"id": "notes"})

    class _FakePackRegistry:
        def list_packs(self) -> list[dict[str, Any]]:
            return [
                {
                    "namespace": "library",
                    "uri": "depot://library/living-issue-author",
                    "id": "library/living-issue-author",
                    "version": "1.2.0",
                    "ability": "author",
                    "path": str(pack_ok),
                },
                {
                    "namespace": "library",
                    "uri": "depot://library/living-issue-author.smartscript.consent",
                    "id": "library/living-issue-author.smartscript.consent",
                    "path": str(consent_a),
                },
                {
                    "namespace": "library",
                    "uri": "depot://library/extra.consent",
                    "id": "library/extra.consent",
                    "path": str(consent_b),
                },
                {
                    "namespace": "library",
                    "uri": "depot://library/notes",
                    "id": "library/notes",
                    "path": str(non_smartscript),
                },
                {
                    "namespace": "other",
                    "uri": "depot://other/ignored",
                    "id": "other/ignored",
                    "path": str(pack_ok),
                },
            ]

    fake_mod = types.SimpleNamespace(PackRegistry=_FakePackRegistry)
    orig_import = importlib.import_module

    def _patched_import(name: str, package: str | None = None) -> Any:
        if name == "smartscript_depot.core.registry":
            return fake_mod
        return orig_import(name, package)

    monkeypatch.setattr(importer.importlib, "import_module", _patched_import)

    res = importer.discover_depot_library_packs(
        cache_dir=tmp_path / "empty_cache",
        bundled_dir=tmp_path / "empty_bundled",
    )
    assert res["tier_used"] == 1
    assert res["depot_available"] is True
    assert res["fallback_reason"] is None
    assert res["uris"] == ["depot://library/living-issue-author"]
    assert all("consent" not in u for u in res["uris"])


def test_uninstalled_depot_degrades_through_tier2_tier3_tier4(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    orig_import = importlib.import_module

    def _raise_missing(name: str, package: str | None = None) -> Any:
        if name == "smartscript_depot.core.registry":
            raise ModuleNotFoundError("No module named 'smartscript_depot'")
        return orig_import(name, package)

    monkeypatch.setattr(importer.importlib, "import_module", _raise_missing)

    empty_cache = tmp_path / "cache"
    empty_bundled = tmp_path / "bundled"

    # Tier 4 sterile fallback
    res4 = importer.discover_depot_library_packs(cache_dir=empty_cache, bundled_dir=empty_bundled)
    assert res4["tier_used"] == 4
    assert res4["depot_available"] is False
    assert res4["fallback_reason"] == "package_not_installed"
    assert "depot://library/living-issue-author" in res4["uris"]
    assert "depot://library/living-issue-auditor" in res4["uris"]
    assert "depot://meta/do" in res4["uris"]

    # Tier 3 bundled offline fallback (consent file must be skipped)
    _write_json(
        empty_bundled / "living-issue-memory-sync.smartscript.json",
        _make_smartscript_payload("library/living-issue-memory-sync"),
    )
    _write_json(empty_bundled / "living-issue-memory-sync.consent.json", {"consent": True})
    res3 = importer.discover_depot_library_packs(cache_dir=empty_cache, bundled_dir=empty_bundled)
    assert res3["tier_used"] == 3
    assert res3["depot_available"] is False
    assert res3["fallback_reason"] == "package_not_installed"
    assert res3["uris"] == ["depot://library/living-issue-memory-sync"]

    # Tier 2 inbound cache (DepotStore record.json + payload.bin)
    pack_dir = empty_cache / "packs" / "living-issue-context-packer-abc123"
    payload_path = _write_json(
        pack_dir / "payload.bin",
        _make_smartscript_payload("library/living-issue-context-packer", version="2.0.0"),
    )
    digest = hashlib.sha256(payload_path.read_bytes()).hexdigest()
    _write_json(
        pack_dir / "record.json",
        {
            "pack_id": "library/living-issue-context-packer",
            "sha256": digest,
            "payload_path": str(payload_path),
            "metadata": {"namespace": "library", "name": "living-issue-context-packer", "version": "2.0.0"},
        },
    )
    res2 = importer.discover_depot_library_packs(cache_dir=empty_cache, bundled_dir=empty_bundled)
    assert res2["tier_used"] == 2
    assert res2["depot_available"] is False
    assert res2["fallback_reason"] == "package_not_installed"
    assert res2["uris"] == ["depot://library/living-issue-context-packer"]


def test_materialize_depot_library_packs_atomic_and_skips_consent(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    pack_file = _write_json(
        src_dir / "living-issue-auditor.smartscript.json",
        _make_smartscript_payload("library/living-issue-auditor", version="1.0.1"),
    )
    consent_a = _write_json(src_dir / "living-issue-auditor.smartscript.consent.json", {"approved": True})
    consent_b = _write_json(src_dir / "other.consent.json", {"approved": True})

    store_dir = tmp_path / "store"
    report = importer.materialize_depot_library_packs(
        store_dir,
        packs=[
            {"uri": "depot://library/living-issue-auditor", "path": str(pack_file)},
            {"uri": "depot://library/living-issue-auditor.smartscript.consent", "path": str(consent_a)},
            {"uri": "depot://library/other.consent", "path": str(consent_b)},
        ],
    )
    assert len(report["written"]) == 1
    assert len(report["skipped"]) == 2
    materialized = store_dir / "living-issue-auditor.smartscript.json"
    assert materialized.is_file()
    assert json.loads(materialized.read_text(encoding="utf-8"))["id"] == "library/living-issue-auditor"
    assert not (store_dir / "living-issue-auditor.smartscript.consent.json").exists()
    assert not (store_dir / "other.consent.json").exists()


def test_bind_pre_dispatch_context_hydrates_living_issue_and_dedups(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    _seed_compiled_smartscripts(ops_dir)
    _seed_living_issue(
        tmp_path,
        8266,
        {
            "title": "BV-3 Depot Launch Hydration",
            "user_story": "Hydrate L3 launches with minimal living issue context",
            "architectural_invariants": ["read-only inbound waterfall", "skip consent json"],
            "rejected_alternatives": ["call sync_packs_v21"],
            "acceptance_criteria": ["filters consent files", "deduplicates by sha256"],
            "siblings": [
                {"title": "Touches context_binding.py", "path": "fractalpus/bus/launch_cells/context_binding.py"},
                {"title": "Unrelated UI tweak", "path": "docs/unrelated.md"},
            ],
            "comments": [
                {"body": "Note about context_binding projection lens"},
                {"body": "Completely unrelated marketing copy"},
            ],
        },
    )

    monkeypatch.setenv("FRACTALPUS_SKIP_S2_BRIEFING", "1")
    monkeypatch.setattr(
        importer.importlib,
        "import_module",
        lambda name, package=None: (_ for _ in ()).throw(ModuleNotFoundError(name)),
    )

    bound, meta, _ov, _ov_id = context_binding._bind_pre_dispatch_context(
        _DummyOB(),
        prompt_text="Implement BV-3",
        slot="l3_bv3",
        level="L3",
        role="builder",
        norm_bus_lvl="l3",
        task_family="feat",
        tags=[],
        title="BV-3",
        owned_globs=["fractalpus/bus/launch_cells/context_binding.py"],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
        epic_issue=8254,
        ticket_issue=8266,
    )

    assert "[LIVING ISSUE CONTEXT]" in bound
    assert "depot://library/living-issue-" in bound
    assert ".ops/github_living_cache/issues/8266.json" in bound
    assert "Touches context_binding.py" in bound
    assert "Unrelated UI tweak" not in bound
    assert "marketing copy" not in bound
    sha = meta["living_issue_ctx_sha256"]
    assert isinstance(sha, str) and len(sha) == 64
    assert isinstance(meta["living_issue_cache_age_s"], float)
    assert meta["living_issue_cache_age_s"] >= 0.0

    # Zero-token steady state: identical digest already present in prompt_text -> deduped
    bound_dup, meta_dup, _, _ = context_binding._bind_pre_dispatch_context(
        _DummyOB(),
        prompt_text=f"Implement BV-3\n(living_issue_ctx_sha256={sha})",
        slot="l3_bv3",
        level="L3",
        role="builder",
        norm_bus_lvl="l3",
        task_family="feat",
        tags=[],
        title="BV-3",
        owned_globs=["fractalpus/bus/launch_cells/context_binding.py"],
        resolved_cwd=tmp_path,
        ops_dir=ops_dir,
        epic_issue=8254,
        ticket_issue=8266,
    )
    assert meta_dup.get("living_issue_ctx_deduped") is True
    assert "[LIVING ISSUE CONTEXT]" not in bound_dup


@pytest.mark.parametrize(
    ("role", "level", "expected_marker", "excluded_marker"),
    [
        ("builder", "L3", "Rejected Alternatives", "Honesty Ladder Target"),
        ("verifier", "L3", "Adversarial Falsification", "Rejected Alternatives"),
        ("chief_of_staff", "L1", "Acceptance Proof", "User Story"),
        ("coordinator", "L1", "North Star", "Rejected Alternatives"),
    ],
)
def test_role_x_level_projection_lenses(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    role: str,
    level: str,
    expected_marker: str,
    excluded_marker: str,
) -> None:
    monkeypatch.setenv("FRACTALPUS_SKIP_S2_BRIEFING", "1")
    _seed_living_issue(
        tmp_path,
        9001,
        {
            "title": "Projection Test",
            "user_story": "Builder-only story prose",
            "architectural_invariants": ["inv-1"],
            "rejected_alternatives": ["alt-1"],
            "acceptance_criteria": ["accept-1"],
            "adversarial_cases": ["adv-1"],
            "honesty_ladder_target": "unit_verified",
            "acceptance_proof": "pytest green",
            "maturity_stage": "in-review",
            "drift_check": "clean",
            "linked_issues": ["#8254"],
            "north_star": "Zero bloat launch hydration",
            "active_risks": ["cache staleness"],
            "decision_log": ["D1: 4-tier waterfall"],
            "dependencies": ["#8264"],
        },
    )

    bound, _meta, _, _ = context_binding._bind_pre_dispatch_context(
        _DummyOB(),
        prompt_text="Work item",
        slot="slot_proj",
        level=level,
        role=role,
        norm_bus_lvl=level.lower(),
        task_family="feat",
        tags=[],
        title="Proj",
        owned_globs=["fractalpus/depot/ssdepot_library_importer.py"],
        resolved_cwd=tmp_path,
        ops_dir=tmp_path / ".ops",
        epic_issue=8254,
        ticket_issue=9001,
    )
    assert expected_marker in bound
    assert excluded_marker not in bound


def test_single_dispatch_passes_epic_and_ticket_issue(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("FRACTALPUS_SKIP_S2_BRIEFING", "1")
    _seed_living_issue(
        tmp_path,
        8266,
        {
            "title": "BV-3 End-to-End Dispatch Hydration",
            "user_story": "Verify real single_dispatch forwards epic_issue and ticket_issue",
            "architectural_invariants": ["read-only inbound waterfall"],
            "acceptance_criteria": ["hydrated through real dispatch_launch_one_lane"],
        },
    )

    captured_rpc: dict[str, Any] = {}

    def _fake_create_full_conversation(**kw: Any) -> tuple[dict[str, Any], str]:
        captured_rpc.update(kw)
        return {"id": "conv-8266"}, str(kw.get("model") or "gemini-helium-medium")

    fake_ob = types.SimpleNamespace(
        normalize_task_family=lambda epic: "feat",
        _make_stigmergic_bridge=lambda *a, **kw: None,
        _is_budget_or_leakage_error=lambda exc: False,
        get_budget_ledger=lambda ops_dir: None,
        budget_reserve_launch=lambda slot, **kw: (None, None),
        budget_finalize_launch=lambda *a, **kw: None,
        _commit_reservation_record_locked=lambda *a, **kw: None,
        _remove_reservation_by_token_locked=lambda *a, **kw: None,
        _record_launch_specialization=None,
        create_full_conversation=_fake_create_full_conversation,
    )
    args = argparse.Namespace(
        slot="l3_bv3",
        title="BV-3 launch",
        project_id="proj-1",
        shifts_dir="",
        no_central_index=True,
        allow_l0_model=False,
        overlay=None,
        no_auto_overlay=True,
        use_jev=False,
        force_jev=False,
        no_jev=True,
        squad_id="",
        hat_ids=(),
        specialist_id="",
    )
    ctx: dict[str, Any] = {
        "proj_id": "proj-1",
        "out_dir": tmp_path / "out",
        "brief_text": "Execute BV-3",
        "tags": [],
        "owned_globs": ["fractalpus/depot/ssdepot_library_importer.py"],
        "norm_bus_lvl": "l3",
        "pcp_level": "L3",
        "pcp_role": "builder",
        "is_coord_one": False,
        "is_sniper": False,
        "sniper_files": [],
        "epic_val": 8254,
        "raw_issue": 8266,
        "is_no_gh": False,
        "parent_issue_val": 8254,
        "resolved_model": "gemini-helium-medium",
        "launch_dispatch_policy": "",
        "l0_goal_meta": None,
        "raw_goal_arg": False,
        "pcp_parent": "parent-cid",
        "resolved_cwd": tmp_path,
        "lane_pool_plan": None,
        "worktree_pool_meta": None,
        "sniper_worktree": None,
        "handoff_from_cid": "",
        "handoff_synthesis_summary": None,
    }

    result = single_dispatch.dispatch_launch_one_lane(
        args,
        ob=fake_ob,
        ctx=ctx,
        reg_path=None,
        reservation_token="",
        effective_repo_root_one=tmp_path,
        budget_ops_dir=tmp_path / ".ops",
    )
    assert result["cid"] == "conv-8266"
    assert "[LIVING ISSUE CONTEXT]" in result["dispatched_prompt"]
    assert "#8266" in result["dispatched_prompt"]
    assert result["pre_dispatch_binding"].get("living_issue_ctx_sha256")
    assert ".ops/github_living_cache/issues/8266.json" in result["dispatched_prompt"]
