"""Proof-of-contract tests for Consumer-Specific Context Membrane (#3126)."""

from __future__ import annotations

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.context_membrane import (
    DEFAULT_MEMBRANE_MAX_BYTES,
    ContextMembraneReceiptV1,
    EvidenceShard,
    assemble_consumer_membrane,
    project_for_consumer,
    resolve_membrane_budget_bytes,
)


def _build_multihop_raw_history() -> tuple[str, list[str], list[str], list[str]]:
    """Build a realistic >25KB raw log with distant req + exception + refutation."""
    requirements = [
        "REQUIREMENT [REQ-001]: All membrane projections MUST preserve distant safety invariants.",
        "REQUIREMENT [REQ-002]: Context budgets MUST be config-driven up to 32768 bytes.",
        "REQUIREMENT [REQ-003]: Consumer packs SHALL include active scars matching owned globs.",
    ]
    exceptions = [
        "EXCEPTION [EXC-101]: Unless offline mode is active, hosted semantic scoring may run with timeout.",
        "EXCEPTION [EXC-102]: Carve-out for tiny explicit unit-test budgets under 512 bytes.",
        "EXCEPTION [EXC-103]: Exempt raw_log heartbeat lines from verbatim retention.",
    ]
    refutations = [
        "REFUTATION [REF-201]: Refuted assumption that 4096-byte truncation preserves multi-hop context.",
        "REFUTATION [REF-202]: Contradiction found: flat head/tail slicing drops middle exceptions.",
        "REFUTATION [REF-203]: Invalidated claim that identical boilerplate serves architect and builder equally.",
    ]
    filler_block = [
        f"INFO worker tick seq={i:04d} subsystem=scheduler queue_depth={i % 7} status=ok"
        for i in range(1, 220)
    ]
    middle_block = [
        f"DEBUG trace step={i:04d} module=cache hit_ratio=0.92 latency_ms={(i % 11) + 1}"
        for i in range(1, 220)
    ]
    tail_block = [
        f"TRACE flush batch={i:04d} bytes_written={128 + (i % 64)} checksum=ok"
        for i in range(1, 180)
    ]

    lines = [
        "diff --git a/fractalpus/context_membrane/joint_sufficiency.py b/fractalpus/context_membrane/joint_sufficiency.py",
        requirements[0],
        requirements[1],
        "[scar-1b7282b02121] A timed-out audit can falsely confirm a P0 fix.",
        "def assemble_consumer_membrane(raw_or_shards, *, role='builder_debug'):",
        *filler_block,
        exceptions[0],
        exceptions[1],
        requirements[2],
        "AssertionError: expected distant exception EXC-101 in projected membrane",
        "@pytest.fixture def membrane_fixture(): return {'mode': 'offline'}",
        *middle_block,
        refutations[0],
        refutations[1],
        exceptions[2],
        *tail_block,
        refutations[2],
        "PR #3126 commit abcdef123456 exit_code=1",
    ]
    return "\n".join(lines), requirements, exceptions, refutations


def test_multihop_preservation_and_token_reduction_eval() -> None:
    raw_dump, requirements, exceptions, refutations = _build_multihop_raw_history()
    assert len(raw_dump.encode("utf-8")) > 30_000

    all_targets = requirements + exceptions + refutations
    for role in ("architect", "builder", "verifier"):
        proj = assemble_consumer_membrane(
            raw_dump,
            role=role,
            level="L3",
            owned_globs=("fractalpus/context_membrane/**",),
            task_family="context_membrane joint_sufficiency",
        )
        assert isinstance(proj.receipt, ContextMembraneReceiptV1)
        receipt = proj.receipt
        assert receipt.schema_version == "ContextMembraneReceiptV1"
        assert receipt.consumer_role == role
        assert receipt.consumer_level == "L3"
        assert receipt.token_reduction_pct >= 35.0, (
            f"role={role} token_reduction_pct={receipt.token_reduction_pct} < 35%"
        )
        assert receipt.contradictions_preserved >= 1
        assert receipt.distant_constraints_preserved >= 1
        assert receipt.preservation_rate_pct >= 95.0, (
            f"role={role} preservation_rate_pct={receipt.preservation_rate_pct} < 95%"
        )
        assert proj.receipts_preserved is True
        assert "exit_code=1" in proj.projected_text

        found = sum(1 for item in all_targets if item.split(":")[0] in proj.projected_text)
        ratio = found / len(all_targets)
        assert ratio >= 0.95, f"role={role} preserved {found}/{len(all_targets)} ({ratio:.1%})"

        payload = proj.to_dict()
        assert payload["receipt"]["token_reduction_pct"] == receipt.token_reduction_pct
        assert payload["receipt"]["consumer_role"] == role


def test_distinct_roles_receive_tailored_packs() -> None:
    shards = [
        EvidenceShard(
            shard_id="req_arch",
            kind="requirement",
            text="MUST enforce disjoint ownership across L3 workers.",
            source_path="fractalpus/context_membrane/joint_sufficiency.py",
        ),
        EvidenceShard(
            shard_id="iface_1",
            kind="interface_def",
            text="def assemble_consumer_membrane(raw_or_shards, *, role='builder_debug')",
            source_path="fractalpus/context_membrane/joint_sufficiency.py",
        ),
        EvidenceShard(
            shard_id="fail_1",
            kind="failing_assertion",
            text="AssertionError: expected EXC-101 to remain intact",
            source_path="tests/test_context_membrane_joint_sufficiency_live.py",
            coupled_with=("fix_1",),
        ),
        EvidenceShard(
            shard_id="fix_1",
            kind="fixture_setup",
            text="@pytest.fixture def sample_pack(): return {}",
            source_path="tests/conftest.py",
            coupled_with=("fail_1",),
        ),
        EvidenceShard(
            shard_id="ref_1",
            kind="refutation",
            text="Refuted naive 4KB cap hypothesis: middle exceptions vanish.",
            source_path="docs/eval.md",
        ),
        EvidenceShard(
            shard_id="ci_1",
            kind="ci_failure",
            text="CI workflow failed with exit_code=1 on shard projection check",
        ),
        EvidenceShard(
            shard_id="noise_1",
            kind="raw_log",
            text="INFO heartbeat tick\n" * 120,
        ),
    ]

    packs = {
        role: assemble_consumer_membrane(shards, role=role, level="L3", task_family="membrane")
        for role in ("architect", "builder", "verifier")
    }

    texts = {role: pack.projected_text for role, pack in packs.items()}
    assert len(set(texts.values())) == 3
    assert "[MEMBRANE:architect]" in texts["architect"]
    assert "[MEMBRANE:builder]" in texts["builder"]
    assert "[MEMBRANE:verifier]" in texts["verifier"]

    # Ordering and formatting reflect distinct role priorities.
    assert "req_arch" in packs["architect"].included_shard_ids
    assert "iface_1" in packs["architect"].included_shard_ids
    assert "ref_1" in packs["architect"].included_shard_ids
    assert "fail_1" not in packs["architect"].included_shard_ids
    assert "fail_1" in packs["builder"].included_shard_ids
    assert "fix_1" in packs["builder"].included_shard_ids
    assert texts["builder"].find("fail_1") < texts["builder"].find("req_arch")
    assert "!! [VERIFY:refutation|ref_1" in texts["verifier"]
    assert "* [INVARIANT|req_arch" in texts["architect"]
    assert "[BUILD:failing_assertion|fail_1]" in texts["builder"]
    assert all("noise_1" not in p.included_shard_ids for p in packs.values())


def test_config_driven_budget_no_4096_choke() -> None:
    assert DEFAULT_MEMBRANE_MAX_BYTES >= 16384
    assert resolve_membrane_budget_bytes(consumer_role="architect") >= 16384
    assert resolve_membrane_budget_bytes(
        consumer_role="builder",
        config={"context_membrane": {"max_bytes": 32768}},
    ) == 32768
    assert resolve_membrane_budget_bytes(
        consumer_role="verifier",
        config={"context_membrane": {"role_budgets": {"verifier": 28672}}},
    ) == 28672
    assert resolve_membrane_budget_bytes(max_bytes=12288, consumer_role="architect") == 12288


def test_owned_glob_and_active_scars_prioritization() -> None:
    shards = [
        EvidenceShard(
            shard_id="other_file",
            kind="interface_def",
            text="def unrelated_helper(): pass",
            source_path="fractalpus/other/helper.py",
        ),
        EvidenceShard(
            shard_id="owned_file",
            kind="interface_def",
            text="def target_entrypoint(): pass",
            source_path="fractalpus/context_membrane/joint_sufficiency.py",
        ),
    ]
    proj = assemble_consumer_membrane(
        shards,
        role="builder",
        owned_globs=("fractalpus/context_membrane/**",),
        active_scars=(
            {
                "scar_id": "scar-membrane-test",
                "summary": "Keep distant exceptions when projecting logs.",
                "file_glob": "fractalpus/context_membrane/**",
            },
        ),
    )
    assert "owned_file" in proj.included_shard_ids
    assert "scar-membrane-test" in proj.included_shard_ids
    assert proj.receipt is not None
    assert proj.receipt.active_scars_preserved >= 1
    assert proj.projected_text.find("owned_file") < proj.projected_text.find("other_file")


def test_jev_scoring_fails_open_and_preserves_safety_floor(monkeypatch) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    shards = [
        EvidenceShard(shard_id="req_1", kind="requirement", text="MUST keep safety floor."),
        EvidenceShard(shard_id="ref_1", kind="refutation", text="Refuted shortcut."),
    ]
    offline_proj = assemble_consumer_membrane(shards, role="verifier", enable_jev=True)
    assert offline_proj.receipt is not None
    assert offline_proj.receipt.scoring_mode == "deterministic_structural"
    assert offline_proj.receipt.jev_model == HOSTED_JEV_MODEL_ID
    assert offline_proj.receipt.jev_live_verified is False

    def _boom(_shard: EvidenceShard, _role: str, _task: str) -> float:
        raise RuntimeError("simulated network outage")

    err_proj = assemble_consumer_membrane(
        shards,
        role="verifier",
        enable_jev=True,
        jev_scorer=_boom,
    )
    assert err_proj.receipt is not None
    assert err_proj.receipt.scoring_mode == "deterministic_structural"
    assert "req_1" in err_proj.included_shard_ids
    assert "ref_1" in err_proj.included_shard_ids

    # Even with a 0.0 semantic score, mandatory contradiction/requirement shards survive.
    low_score_proj = project_for_consumer(
        shards,
        consumer_role="architect",
        enable_jev=True,
        jev_scorer=lambda _s, _r, _t: 0.0,
    )
    assert low_score_proj.receipt is not None
    assert low_score_proj.receipt.scoring_mode == "jev_custom_scorer"
    assert low_score_proj.receipt.jev_scored_count == 2
    assert "req_1" in low_score_proj.included_shard_ids
    assert "ref_1" in low_score_proj.included_shard_ids


def test_cross_cone_refutation_escalates_for_new_roles() -> None:
    req = EvidenceShard(
        shard_id="req_latency",
        kind="requirement",
        text="MUST keep cold-start under 50ms",
        cone_id="cone_runtime",
    )
    ref = EvidenceShard(
        shard_id="ref_latency",
        kind="refutation",
        text="Refuted: cold-start hits 210ms when plugin registry loads",
        cone_id="cone_plugins",
    )
    for role in ("architect", "builder", "verifier"):
        proj = assemble_consumer_membrane([req, ref], role=role)
        assert proj.decision == "escalate"
        assert "req_latency" in proj.included_shard_ids
        assert "ref_latency" in proj.included_shard_ids
        assert len(proj.cross_cone_conflicts) >= 1
