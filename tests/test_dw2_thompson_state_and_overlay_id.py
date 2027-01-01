"""Behavioral tests for DW-2 #8651: thompson_state.json materialization & overlay_id stamping."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.bus.launch_cells.context_binding import _bind_pre_dispatch_context
from fractalpus.routing.thompson_bandit import (
    BanditObservation,
    ContextualThompsonBandit,
    rebuild_thompson_state_from_ledger,
)


class _DummyOrchestrator:
    """Minimal orchestrator stub for _bind_pre_dispatch_context without overlay files."""

    def _resolve_auto_specialist_overlay(self, **_kwargs: Any) -> tuple[Any, str]:
        return None, ""

    def _load_verified_capsule_injection(self, **_kwargs: Any) -> str:
        return ""


def test_rebuild_thompson_state_skips_malformed_and_writes_bomless_json(tmp_path: Path) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"
    state_path = tmp_path / "routing" / "thompson_state.json"

    lines = [
        json.dumps(
            {
                "role": "builder",
                "gear": "cruise",
                "task_family": "bugfix",
                "model": "test-model-a",
                "passed": True,
            }
        ),
        json.dumps(
            {
                "role": "builder",
                "gear": "cruise",
                "task_family": "bugfix",
                "model": "test-model-a",
                "passed": False,
            }
        ),
        json.dumps(
            {
                "role": "verifier",
                "gear": "turbo",
                "task_family": "audit",
            }
        ),
        'tor"}}',
        json.dumps(["not", "a", "dict"]),
    ]
    ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

    state = rebuild_thompson_state_from_ledger(ledger, state_path)

    assert state_path.is_file()
    raw_bytes = state_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")

    disk_state = json.loads(raw_bytes.decode("utf-8"))
    assert disk_state["sample_count"] == 3
    assert disk_state["valid_lines"] == 3
    assert disk_state["outcome_samples"] == 2
    assert disk_state["invalid_lines_skipped"] == 2
    assert disk_state["total_ledger_rows"] == 5
    assert state["arms"] == disk_state["arms"]

    arm = disk_state["arms"]["builder|cruise|bugfix"]
    assert arm["n_observations"] == 2
    assert arm["alpha"] == 2.0
    assert arm["beta"] == 2.0
    assert arm["model"] == "test-model-a"


def test_ingest_routing_ledger_tracks_invalid_lines_and_persists_state(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ledger = ops_dir / "routing_ledger.jsonl"
    ledger.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "conversation_id": "conv-1",
                        "role": "builder",
                        "gear": "cruise",
                        "complexity_bucket": "medium",
                        "repo_stack": "python",
                        "passed": True,
                        "verified": True,
                    }
                ),
                'broken json line',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    bandit = ContextualThompsonBandit(ops_dir=ops_dir)
    bandit.ingest_routing_ledger(ledger, require_verified=False)

    assert bandit.invalid_lines_skipped == 1
    state_path = ops_dir / "routing" / "thompson_state.json"
    assert state_path.is_file()
    raw = state_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    payload = json.loads(raw.decode("utf-8"))
    assert payload["invalid_lines_skipped"] == 1
    assert isinstance(payload["arms"], dict)

    # observe() keeps persisted state fresh
    bandit.observe(
        BanditObservation(
            gear="high",
            level="L3",
            role="verifier",
            complexity_bucket="high",
            repo_stack="python",
            pass_at_1=True,
        )
    )
    updated = json.loads(state_path.read_text(encoding="utf-8"))
    assert updated["sample_count"] >= 1


def test_bind_pre_dispatch_context_stamps_overlay_id_and_routing_arm(tmp_path: Path) -> None:
    ob = _DummyOrchestrator()

    # Builder lane with no explicit overlay file
    _prompt_b, meta_b, _ov_b, _auto_b = _bind_pre_dispatch_context(
        ob,
        prompt_text="Implement scoped fix",
        slot="slot-b1",
        level="L3",
        role="builder",
        norm_bus_lvl="l3",
        task_family="bugfix",
        tags=["routing"],
        title="Fix routing state",
        owned_globs=["fractalpus/routing/thompson_bandit.py"],
        resolved_cwd=tmp_path,
        ops_dir=tmp_path / ".ops",
        no_auto_overlay=True,
    )
    assert meta_b["overlay_id"]
    assert meta_b["overlay_id"] == "role:builder"
    assert meta_b["routing_arm"]["overlay_id"] == meta_b["overlay_id"]
    assert meta_b["routing_arm"]["role"] == "builder"
    assert meta_b["routing_arm"]["level"] == "l3"
    assert meta_b["routing_arm"]["gear"]

    # Coordinator lane with suppressed overlay
    _prompt_c, meta_c, _ov_c, _auto_c = _bind_pre_dispatch_context(
        ob,
        prompt_text="Coordinate wave",
        slot="slot-c1",
        level="L2",
        role="coordinator",
        norm_bus_lvl="l2",
        task_family="orchestration",
        tags=[],
        title="Coordinate DW-2",
        owned_globs=[],
        resolved_cwd=tmp_path,
        ops_dir=tmp_path / ".ops",
    )
    assert meta_c["overlay_id"]
    assert meta_c["overlay_id"] == "coord:coordinator"
    assert meta_c["routing_arm"]["overlay_id"] == meta_c["overlay_id"]
    assert meta_c["routing_arm"]["role"] == "coordinator"
    assert meta_c["routing_arm"]["level"] == "l2"
    assert meta_c["routing_arm"]["gear"]
