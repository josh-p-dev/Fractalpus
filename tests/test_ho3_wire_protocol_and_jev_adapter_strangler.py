"""Behavioral tests for HO-3 (#9331) Strangler-Fig extraction.

Verifies:
- Both extracted cells exist and are strictly < 800 LOC.
- Both original monoliths have meaningfully reduced LOC vs 2,018 and 2,002.
- Public APIs remain re-exported and behaviorally compatible.
"""

from __future__ import annotations

from pathlib import Path

from fractalpus import wire_protocol as wp
from fractalpus.smartscripts import jev_s1_adapter as jsa
from fractalpus.strangler_cells import jev_s1_adapter_helpers as jsa_helpers
from fractalpus.strangler_cells import wire_protocol_helpers as wp_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]


def _loc(rel_path: str) -> int:
    return len((REPO_ROOT / rel_path).read_text(encoding="utf-8").splitlines())


def test_strangler_cells_exist_and_under_800_loc() -> None:
    wp_helper_loc = _loc("fractalpus/strangler_cells/wire_protocol_helpers.py")
    jev_helper_loc = _loc("fractalpus/strangler_cells/jev_s1_adapter_helpers.py")
    assert 0 < wp_helper_loc < 800
    assert 0 < jev_helper_loc < 800


def test_monoliths_reduced_from_baseline() -> None:
    assert _loc("fractalpus/wire_protocol.py") < 2018
    assert _loc("fractalpus/smartscripts/jev_s1_adapter.py") < 2002


def test_wire_protocol_reexports_and_roundtrip() -> None:
    for name in (
        "CodebookEvolver",
        "EventSubscriptionBus",
        "EvolutionReport",
        "FlattenResult",
        "SidecarDecoderSentinel",
        "SpookyAlert",
        "StigmergicTrigger",
        "SubscriptionRule",
    ):
        assert getattr(wp, name) is getattr(wp_helpers, name)

    reg = wp._default_registry()
    lex = wp.default_lexicon_v1()
    frame = wp.encode_frame("STATUS", {"state": "ok", "msg": "hello"}, lex)
    decoded = wp.decode_frame(frame, reg)
    assert decoded.payload["state"] == "ok"

    sentinel = wp.SidecarDecoderSentinel(reg)
    res = sentinel.flatten_to_english(frame)
    assert res.roundtrip_ok is True
    assert res.deterministic_coverage == 1.0

    graph = wp.EvidenceGraph()
    bus = wp.EventSubscriptionBus(graph)
    bus.subscribe(
        wp.SubscriptionRule(
            rule_id="r1",
            entity_pattern="task:*",
            predicate_spec={"builtin": "premature_closure"},
            action_trigger="notify",
        )
    )
    triggers = bus.publish_state_transition("task:1", {"status": "done", "tests_failed": 1})
    assert len(triggers) == 1
    assert triggers[0].rule_id == "r1"


def test_jev_s1_adapter_reexports_and_smoke() -> None:
    for name in (
        "validate_image_bytes",
        "count_asset_refs",
        "parse_retry_after",
        "compress_zstd_safe",
        "build_multipart_form_data",
        "mask_black_rects",
        "mask_state_images",
        "check_p1_drift_flattening",
        "propose_drift_heal",
    ):
        assert callable(getattr(jsa, name))
        assert callable(getattr(jsa_helpers, name))

    assert jsa.parse_retry_after("5") == 5.0
    body, content_type = jsa.build_multipart_form_data({"k": "v"}, {})
    assert b"v" in body
    assert "multipart/form-data; boundary=" in content_type
