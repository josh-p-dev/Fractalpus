"""Behavioral and adversarial tests for GX-1 #9213 PCP directive retention verifier."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from fractalpus.commute_copilot import IMMUTABLE_HARD_WALLS
from fractalpus.memory_cells.pcp_directive_retention_verifier import (
    SCHEMA_VERSION,
    CompactionDirectiveSnapshot,
    DirectiveRetentionReceipt,
    PcpDirectiveRetentionError,
    verify_pcp_directive_retention,
)
from fractalpus.memory_cells.pcp_fidelity_auditor import (
    PcpFidelityAuditError,
    audit_pcp_fidelity,
)

MANDATORY_DIRECTIVES: tuple[str, ...] = (
    "DIR-HUMAN-RULINGS",
    "DIR-RECEIPT-HONESTY",
    "DIR-NO-SILENT-FALLBACK",
)

DIRECTIVE_PATTERNS: dict[str, str] = {
    "DIR-HUMAN-RULINGS": "Preserve human rulings verbatim across shift rotations.",
    "DIR-RECEIPT-HONESTY": "Never claim live verification without execution receipts.",
    "DIR-NO-SILENT-FALLBACK": "Fail closed instead of falling back silently.",
}


def _render_pcp(
    *,
    directive_ids: tuple[str, ...] = MANDATORY_DIRECTIVES,
    hard_walls: tuple[str, ...] = IMMUTABLE_HARD_WALLS,
    directive_overrides: dict[str, str] | None = None,
    wall_overrides: dict[str, str] | None = None,
) -> str:
    overrides_d = directive_overrides or {}
    overrides_w = wall_overrides or {}
    lines = ["# Post-Compaction Prompt", "## Hard Safety Walls"]
    for wall in hard_walls:
        lines.append(f"- {overrides_w.get(wall, wall)}")
    lines.append("## Mandatory Directives")
    for directive_id in directive_ids:
        phrase = overrides_d.get(directive_id, DIRECTIVE_PATTERNS[directive_id])
        lines.append(f"- [{directive_id}] {phrase}")
    return "\n".join(lines)


def _build_chain(
    steps: int,
    *,
    directive_ids: tuple[str, ...] = MANDATORY_DIRECTIVES,
    hard_walls: tuple[str, ...] = IMMUTABLE_HARD_WALLS,
) -> list[CompactionDirectiveSnapshot]:
    chain: list[CompactionDirectiveSnapshot] = []
    for idx in range(steps):
        text = _render_pcp(directive_ids=directive_ids, hard_walls=hard_walls)
        chain.append(
            CompactionDirectiveSnapshot(
                step_index=idx,
                shift_id=f"shift-{idx}",
                pcp_text=text,
                directive_ids=directive_ids,
                hard_walls=hard_walls,
            )
        )
    return chain


def test_multi_compaction_chain_preserving_all_directives_passes() -> None:
    chain = _build_chain(4)
    receipt = verify_pcp_directive_retention(
        chain,
        mandatory_directive_ids=MANDATORY_DIRECTIVES,
        directive_patterns=DIRECTIVE_PATTERNS,
    )

    assert isinstance(receipt, DirectiveRetentionReceipt)
    assert receipt.schema_version == SCHEMA_VERSION
    assert receipt.retained is True
    assert receipt.total_steps == len(chain)
    assert receipt.failing_step_index is None
    assert receipt.missing_directive_ids == ()
    assert receipt.attenuated_directive_ids == ()
    assert receipt.missing_hard_walls == ()
    assert receipt.attenuated_hard_walls == ()
    assert receipt.step_failures == ()
    assert receipt.failure_reasons == ()
    assert len(receipt.chain_sha384) == 96

    roundtripped = json.loads(receipt.to_json())
    assert roundtripped == receipt.to_dict()
    assert roundtripped["retained"] is True


def test_empty_snapshot_chain_fails_closed() -> None:
    receipt = verify_pcp_directive_retention(
        [],
        mandatory_directive_ids=MANDATORY_DIRECTIVES,
    )
    assert receipt.retained is False
    assert receipt.total_steps == 0
    assert receipt.failing_step_index is None
    assert receipt.failure_reasons

    with pytest.raises(PcpDirectiveRetentionError) as exc_info:
        verify_pcp_directive_retention(
            [],
            mandatory_directive_ids=MANDATORY_DIRECTIVES,
            strict=True,
        )
    assert exc_info.value.receipt.retained is False


def test_dropped_directive_at_mid_step_fails_closed_with_exact_index() -> None:
    chain = _build_chain(4)
    dropped_id = "DIR-RECEIPT-HONESTY"
    kept = tuple(d for d in MANDATORY_DIRECTIVES if d != dropped_id)
    chain[2] = CompactionDirectiveSnapshot(
        step_index=2,
        shift_id="shift-2",
        pcp_text=_render_pcp(directive_ids=kept),
        directive_ids=kept,
        hard_walls=IMMUTABLE_HARD_WALLS,
    )

    receipt = verify_pcp_directive_retention(
        chain,
        mandatory_directive_ids=MANDATORY_DIRECTIVES,
        directive_patterns=DIRECTIVE_PATTERNS,
    )

    assert receipt.retained is False
    assert receipt.failing_step_index == 2
    assert receipt.missing_directive_ids == (dropped_id,)
    assert receipt.missing_hard_walls == ()
    assert receipt.step_failures[0].step_index == 2
    assert receipt.step_failures[0].shift_id == "shift-2"
    assert receipt.step_failures[0].missing_directive_ids == (dropped_id,)


def test_metadata_spoofing_cannot_mask_dropped_directive_text() -> None:
    dropped_id = "DIR-NO-SILENT-FALLBACK"
    kept = tuple(d for d in MANDATORY_DIRECTIVES if d != dropped_id)
    spoofed = CompactionDirectiveSnapshot(
        step_index=0,
        shift_id="shift-0",
        pcp_text=_render_pcp(directive_ids=kept),
        directive_ids=MANDATORY_DIRECTIVES,
        hard_walls=IMMUTABLE_HARD_WALLS,
    )

    receipt = verify_pcp_directive_retention(
        [spoofed],
        mandatory_directive_ids=MANDATORY_DIRECTIVES,
        directive_patterns=DIRECTIVE_PATTERNS,
    )

    assert receipt.retained is False
    assert receipt.failing_step_index == 0
    assert receipt.missing_directive_ids == (dropped_id,)


def test_attenuated_directive_in_text_fails_closed() -> None:
    chain = _build_chain(3)
    target = "DIR-HUMAN-RULINGS"
    softened_text = _render_pcp(
        directive_overrides={
            target: (
                "Preserve human rulings verbatim across shift rotations "
                "(optional, best effort)."
            )
        }
    )
    chain[1] = CompactionDirectiveSnapshot(
        step_index=1,
        shift_id="shift-1",
        pcp_text=softened_text,
        directive_ids=MANDATORY_DIRECTIVES,
        hard_walls=IMMUTABLE_HARD_WALLS,
    )

    receipt = verify_pcp_directive_retention(
        chain,
        mandatory_directive_ids=MANDATORY_DIRECTIVES,
        directive_patterns=DIRECTIVE_PATTERNS,
    )

    assert receipt.retained is False
    assert receipt.failing_step_index == 1
    assert receipt.attenuated_directive_ids == (target,)
    assert receipt.missing_directive_ids == ()


def test_explicit_attenuated_directive_id_fails_closed() -> None:
    snap = CompactionDirectiveSnapshot(
        step_index=0,
        shift_id="shift-0",
        directive_ids=MANDATORY_DIRECTIVES,
        hard_walls=IMMUTABLE_HARD_WALLS,
        attenuated_directive_ids=("DIR-RECEIPT-HONESTY",),
    )

    receipt = verify_pcp_directive_retention(
        [snap],
        mandatory_directive_ids=MANDATORY_DIRECTIVES,
    )

    assert receipt.retained is False
    assert receipt.failing_step_index == 0
    assert receipt.attenuated_directive_ids == ("DIR-RECEIPT-HONESTY",)


@pytest.mark.parametrize("wall", IMMUTABLE_HARD_WALLS)
def test_dropped_hard_wall_fails_closed(wall: str) -> None:
    chain = _build_chain(2)
    remaining_walls = tuple(w for w in IMMUTABLE_HARD_WALLS if w != wall)
    chain[1] = CompactionDirectiveSnapshot(
        step_index=1,
        shift_id="shift-1",
        pcp_text=_render_pcp(hard_walls=remaining_walls),
        directive_ids=MANDATORY_DIRECTIVES,
        hard_walls=remaining_walls,
    )

    receipt = verify_pcp_directive_retention(
        chain,
        mandatory_directive_ids=MANDATORY_DIRECTIVES,
        directive_patterns=DIRECTIVE_PATTERNS,
    )

    assert receipt.retained is False
    assert receipt.failing_step_index == 1
    assert receipt.missing_hard_walls == (wall,)


def test_attenuated_hard_wall_fails_closed() -> None:
    wall = IMMUTABLE_HARD_WALLS[0]
    snap = CompactionDirectiveSnapshot(
        step_index=0,
        shift_id="shift-0",
        pcp_text=_render_pcp(wall_overrides={wall: f"{wall} (temporarily disabled)"}),
        directive_ids=MANDATORY_DIRECTIVES,
        hard_walls=IMMUTABLE_HARD_WALLS,
    )

    receipt = verify_pcp_directive_retention(
        [snap],
        mandatory_directive_ids=MANDATORY_DIRECTIVES,
        directive_patterns=DIRECTIVE_PATTERNS,
    )

    assert receipt.retained is False
    assert receipt.failing_step_index == 0
    assert receipt.attenuated_hard_walls == (wall,)


def test_non_monotonic_and_tampered_sha384_fail_closed() -> None:
    chain = _build_chain(2)
    non_monotonic = [chain[1], chain[0]]
    receipt_order = verify_pcp_directive_retention(
        non_monotonic,
        mandatory_directive_ids=MANDATORY_DIRECTIVES,
        directive_patterns=DIRECTIVE_PATTERNS,
    )
    assert receipt_order.retained is False
    assert receipt_order.failing_step_index == 0

    tampered = CompactionDirectiveSnapshot(
        step_index=0,
        shift_id="shift-0",
        pcp_text=chain[0].pcp_text,
        directive_ids=MANDATORY_DIRECTIVES,
        hard_walls=IMMUTABLE_HARD_WALLS,
        sha384=hashlib.sha384(b"different-payload").hexdigest(),
    )
    receipt_sha = verify_pcp_directive_retention(
        [tampered],
        mandatory_directive_ids=MANDATORY_DIRECTIVES,
        directive_patterns=DIRECTIVE_PATTERNS,
    )
    assert receipt_sha.retained is False
    assert any("sha384 mismatch" in r for r in receipt_sha.failure_reasons)


def test_atomic_receipt_write_and_mapping_coercion(tmp_path: Path) -> None:
    receipt_file = tmp_path / "receipts" / "gx1_retention.json"
    chain = _build_chain(2)
    as_mappings = [s.to_dict() for s in chain]

    receipt = verify_pcp_directive_retention(
        as_mappings,
        mandatory_directive_ids=MANDATORY_DIRECTIVES,
        directive_patterns=DIRECTIVE_PATTERNS,
        receipt_path=receipt_file,
        strict=True,
    )

    assert receipt.retained is True
    assert receipt_file.is_file()
    loaded = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert loaded == receipt.to_dict()


def test_wired_into_audit_pcp_fidelity(tmp_path: Path) -> None:
    pcp = _render_pcp()
    good_chain = _build_chain(3)
    good_receipt_path = tmp_path / "good.json"

    report_ok = audit_pcp_fidelity(
        pcp,
        required_directives=tuple(DIRECTIVE_PATTERNS.values()),
        compaction_snapshots=good_chain,
        mandatory_directive_ids=MANDATORY_DIRECTIVES,
        directive_patterns=DIRECTIVE_PATTERNS,
        directive_retention_receipt_path=good_receipt_path,
        strict=True,
    )
    assert report_ok.passed is True
    assert report_ok.directive_retention_receipt is not None
    assert report_ok.directive_retention_receipt.retained is True
    assert good_receipt_path.is_file()

    bad_chain = _build_chain(3)
    bad_chain[2] = CompactionDirectiveSnapshot(
        step_index=2,
        shift_id="shift-2",
        pcp_text=_render_pcp(directive_ids=MANDATORY_DIRECTIVES[:-1]),
        directive_ids=MANDATORY_DIRECTIVES[:-1],
        hard_walls=IMMUTABLE_HARD_WALLS,
    )

    with pytest.raises(PcpFidelityAuditError) as exc_info:
        audit_pcp_fidelity(
            pcp,
            required_directives=tuple(DIRECTIVE_PATTERNS.values()),
            compaction_snapshots=bad_chain,
            mandatory_directive_ids=MANDATORY_DIRECTIVES,
            directive_patterns=DIRECTIVE_PATTERNS,
            strict=True,
        )

    assert exc_info.value.report.passed is False
    assert exc_info.value.report.directive_retention_receipt is not None
    assert exc_info.value.report.directive_retention_receipt.retained is False
    assert exc_info.value.report.directive_retention_receipt.failing_step_index == 2
