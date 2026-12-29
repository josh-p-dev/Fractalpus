"""Tests for UNCORK-02 de-throttling across Ghost Hands, Visual QA, SquadProcess, RSI, and Merge Train."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.ghost_hands import ghost_hands as gh_mod
from fractalpus.ghost_hands import visual_qa_runner as vqa_mod
from fractalpus.ghost_hands import web_swarm as ws_mod
from fractalpus.rsi import lineage as lineage_mod
from fractalpus.sovereign import squad_process as sp_mod
from fractalpus import train_autopilot as ta_mod


def test_ghost_hands_run_web_tab_uses_unlimited_max_tabs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_orch_kwargs: list[dict[str, object]] = []

    class _FakeOrchestrator:
        def __init__(self, **kwargs: object) -> None:
            captured_orch_kwargs.append(dict(kwargs))

        def run_tasks(self, tasks: list[object]) -> dict[str, object]:
            return {"ok": True, "tasks": len(tasks)}

    class _FakeSpec:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

    monkeypatch.setattr(ws_mod, "WebSwarmOrchestrator", _FakeOrchestrator)
    monkeypatch.setattr(ws_mod, "TabTaskSpec", _FakeSpec)
    for attr in ("run_swarm_tab", "browse_tab", "execute_tab", "WebSwarm"):
        if hasattr(ws_mod, attr):
            monkeypatch.setattr(ws_mod, attr, None)

    gh = gh_mod.GhostHands(gh_mod.GhostHandsConfig(repo_root=tmp_path))
    backend, result = gh._run_web_tab(
        0,
        {"target": "https://example.com", "url": "https://example.com", "action": "browse"},
        mode="persistent_profile",
        transport=None,
    )
    assert backend == "web_swarm"
    assert result == {"ok": True, "tasks": 1}
    assert len(captured_orch_kwargs) == 1
    assert captured_orch_kwargs[0]["max_tabs"] is None


def test_ghost_hands_act_universal_no_max_tabs_one_clamp(tmp_path: Path) -> None:
    gh = gh_mod.GhostHands(
        gh_mod.GhostHandsConfig(repo_root=tmp_path),
        modality_router=None,
    )
    calls: list[dict[str, object]] = []

    def _fake_browse_swarm(targets: object, **kwargs: object) -> dict[str, object]:
        calls.append({"targets": targets, **kwargs})
        return {"ok": True, "abstained": False, "handoffs": []}

    gh.browse_swarm = _fake_browse_swarm  # type: ignore[method-assign]

    res_default = gh.act_universal(
        {
            "surface": "browser",
            "target": "https://example.com",
            "action": "browse",
        }
    )
    assert res_default["ok"] is True
    assert calls[0]["max_tabs"] is None

    res_override = gh.act_universal(
        {
            "surface": "browser",
            "target": "https://example.com",
            "action": "browse",
            "max_tabs": 7,
        }
    )
    assert res_override["ok"] is True
    assert calls[1]["max_tabs"] == 7


def test_web_swarm_dethrottled_defaults_and_overrides() -> None:
    assert ws_mod.DEFAULT_MAX_PER_DOMAIN == 16
    assert ws_mod.DEFAULT_MAX_429_RETRIES == 8
    assert ws_mod.DEFAULT_SWARM_TABS is None

    orch = ws_mod.WebSwarmOrchestrator()
    assert orch.max_tabs is None
    assert orch.max_per_domain == 16
    assert orch.max_429_retries == 8

    custom = ws_mod.WebSwarmOrchestrator(max_tabs=4, max_per_domain=5, max_429_retries=2)
    assert custom.max_tabs == 4
    assert custom.max_per_domain == 5
    assert custom.max_429_retries == 2


def test_visual_qa_runner_dethrottled_budget_and_indexing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert vqa_mod._MAX_INDEXED_ELEMENTS == 5000
    assert vqa_mod._MAX_LOOKUP_PROBES == 100

    # Verify HTML fallback parser indexes > 250 elements without truncating at old gag.
    button_count = 400
    html = (
        "<html><body>"
        + "".join(f'<button id="b{i}">Btn {i}</button>' for i in range(button_count))
        + "</body></html>"
    )
    parser = vqa_mod._StaticHtmlFallbackParser(base_file=None)
    parser.feed(html)
    assert len(parser.elements) == button_count
    assert len(parser.elements) > 250

    captured_budgets: list[vqa_mod.VisionSearchBudget] = []

    class _FakePyramid:
        def __init__(self, ask_pack_fn: object) -> None:
            self.ask_pack_fn = ask_pack_fn

        def inspect_visual_defects(
            self,
            screenshot_path: str,
            *,
            rubric: str,
            budget: vqa_mod.VisionSearchBudget,
        ) -> object:
            captured_budgets.append(budget)
            return SimpleNamespace(
                matches=[],
                abstained=False,
                abstain_reason=None,
                requests_made=1,
                estimated_cost_usd=0.0,
                answered_model=None,
                tiles_inspected=1,
            )

    monkeypatch.setattr(vqa_mod, "JevVisualPyramid", _FakePyramid)

    dummy_shot = tmp_path / "shot.png"
    dummy_shot.write_bytes(b"\x89PNG\r\n\x1a\n")
    summary, defects = vqa_mod._run_vision_audit("jev-pyramid", str(dummy_shot))
    assert summary["status"] == "ok"
    assert defects == []
    assert len(captured_budgets) == 1
    b = captured_budgets[0]
    assert b.max_requests == 64
    assert b.max_tiles == 64
    assert b.max_cost_usd == pytest.approx(50.0)
    assert b.max_seconds == pytest.approx(180.0)


def test_squad_process_concurrency_scales_by_ram_not_cpu_clamp() -> None:
    # 16 GB free RAM should scale to 1,000+ concurrent I/O-bound micro-minds even on 4 logical CPUs.
    assert (
        sp_mod.compute_adaptive_concurrency(
            1000, os_cpu_count=4, available_ram_mb=16384
        )
        == 1000
    )
    assert (
        sp_mod.compute_adaptive_concurrency(
            2000, os_cpu_count=16, available_ram_mb=16384
        )
        == 1024
    )
    # Explicit ram_mb_per_worker and live 429 pressure_factor remain strictly enforced.
    assert (
        sp_mod.compute_adaptive_concurrency(
            128, os_cpu_count=16, available_ram_mb=512, ram_mb_per_worker=32
        )
        == 16
    )
    assert (
        sp_mod.compute_adaptive_concurrency(
            2000,
            os_cpu_count=4,
            available_ram_mb=16384,
            pressure_factor=0.25,
        )
        == 256
    )


def test_rsi_lineage_dethrottled_defaults_and_explicit_overrides() -> None:
    assert lineage_mod.MAX_PATCH_FILES == 64
    assert lineage_mod.MAX_PATCH_KEYS == 128
    assert lineage_mod.MAX_PATCH_BYTES == 524288

    # 12 files, 12 keys, >10 KB payload passes default validation (used to fail at 2/8/8192).
    patch = {
        "files": [f"fractalpus/mod_{i}.py" for i in range(12)],
        **{f"rule_{i}": "x" * 900 for i in range(11)},
    }
    proposal = lineage_mod.create_mutation_proposal(
        proposal_id="prop-uncork-02",
        target_surface="routing",
        reason="Verify multi-file RSI patch passes default limits",
        diff_or_patch=patch,
        rollback_pointer="git:HEAD~1",
        risk_tier="low",
        max_waves=3,
    )
    assert proposal.proposal_id == "prop-uncork-02"

    # Explicit overrides still fail closed when callers request tighter bounds.
    with pytest.raises(ValueError, match="diff_or_patch_too_many_files"):
        lineage_mod.create_mutation_proposal(
            proposal_id="prop-override-files",
            target_surface="routing",
            reason="Explicit file limit",
            diff_or_patch=patch,
            rollback_pointer="git:HEAD~1",
            risk_tier="low",
            max_waves=3,
            max_patch_files=2,
        )
    with pytest.raises(ValueError, match="diff_or_patch_too_many_keys"):
        lineage_mod.create_mutation_proposal(
            proposal_id="prop-override-keys",
            target_surface="routing",
            reason="Explicit key limit",
            diff_or_patch=patch,
            rollback_pointer="git:HEAD~1",
            risk_tier="low",
            max_waves=3,
            max_patch_keys=4,
        )
    with pytest.raises(ValueError, match="diff_or_patch_too_large"):
        lineage_mod.create_mutation_proposal(
            proposal_id="prop-override-bytes",
            target_surface="routing",
            reason="Explicit byte limit",
            diff_or_patch=patch,
            rollback_pointer="git:HEAD~1",
            risk_tier="low",
            max_waves=3,
            max_patch_bytes=256,
        )


def test_train_autopilot_dethrottled_defaults() -> None:
    assert ta_mod.DEFAULT_MAX_BATCH_SIZE == 64
    assert ta_mod.DEFAULT_MAX_BISECT_DEPTH == 8
    assert ta_mod.DEFAULT_MAX_REBASE_ATTEMPTS == 6
