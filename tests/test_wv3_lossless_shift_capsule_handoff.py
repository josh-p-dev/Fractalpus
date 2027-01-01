"""Behavioral unit tests for WV-3 (#7312): lossless shift capsule handoff
synthesis and 3-Gear SmartScript verification hooks.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.shift_capsule import (
    MAX_CAPSULE_CHARS,
    ShiftCapsuleV1,
    ShiftHandoffSynthesisResult,
    ThreeGearVerificationResult,
    build_shift_capsule,
    load_shift_capsule,
    render_capsule_injection,
    save_shift_capsule,
    synthesize_handoff_capsule,
    verify_handoff_three_gear,
    verify_shift_capsule,
)

_BASE_NOW = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
_EXPIRED_NOW = _BASE_NOW + timedelta(hours=25)
_GIT_HEAD = "deadbeefcafebabe0123456789abcdef01234567"


def _make_workspace(tmp_path: Path) -> tuple[Path, Path]:
    file_a = tmp_path / "pkg" / "alpha.py"
    file_b = tmp_path / "pkg" / "beta.py"
    file_a.parent.mkdir(parents=True, exist_ok=True)
    file_a.write_text("VALUE = 1\n", encoding="utf-8")
    file_b.write_text("OTHER = 2\n", encoding="utf-8")
    return file_a, file_b


def _build_sample_capsule(tmp_path: Path) -> ShiftCapsuleV1:
    file_a, file_b = _make_workspace(tmp_path)
    return build_shift_capsule(
        scope_id="wv3-scope",
        wave_id="wave-3",
        git_head_sha=_GIT_HEAD,
        covered_files=[file_a, file_b],
        base_dir=tmp_path,
        verified_receipts=[
            {"cmd": "pytest tests/test_alpha.py", "exit_code": 0, "depends_on": [file_a]},
            {"cmd": "pytest tests/test_beta.py", "exit_code": 0, "depends_on": [file_b]},
        ],
        invariants=[
            {"text": "Alpha invariant holds", "depends_on": [file_a]},
            {"text": "Beta invariant holds", "depends_on": [file_b]},
        ],
        blackboard_pointers=["board:#10", "board:#11"],
        ttl_seconds=3600.0,
        now=_BASE_NOW,
    )


class TestFiveGateFreshnessProof:
    def test_fresh_when_files_match(self, tmp_path: Path) -> None:
        capsule = _build_sample_capsule(tmp_path)
        verified = verify_shift_capsule(capsule, base_dir=tmp_path, now=_BASE_NOW)

        assert verified.freshness_status == "fresh"
        assert verified.stale_files == []
        assert all(not inv["stale"] for inv in verified.invariants)
        assert all(not rec["stale"] for rec in verified.verified_receipts)

    def test_partial_stale_granular_dependency_invalidation(self, tmp_path: Path) -> None:
        capsule = _build_sample_capsule(tmp_path)
        (tmp_path / "pkg" / "alpha.py").write_text("VALUE = 999\n", encoding="utf-8")

        verified = verify_shift_capsule(capsule, base_dir=tmp_path, now=_BASE_NOW)

        assert verified.freshness_status == "partial_stale"
        assert verified.stale_files == ["pkg/alpha.py"]

        inv_by_text = {inv["text"]: inv["stale"] for inv in verified.invariants}
        assert inv_by_text["Alpha invariant holds"] is True
        assert inv_by_text["Beta invariant holds"] is False

        rec_by_cmd = {rec["cmd"]: rec["stale"] for rec in verified.verified_receipts}
        assert rec_by_cmd["pytest tests/test_alpha.py"] is True
        assert rec_by_cmd["pytest tests/test_beta.py"] is False

    def test_expired_when_now_past_expiry(self, tmp_path: Path) -> None:
        capsule = _build_sample_capsule(tmp_path)
        verified = verify_shift_capsule(capsule, base_dir=tmp_path, now=_EXPIRED_NOW)

        assert verified.freshness_status == "expired"

    @pytest.mark.parametrize(
        "mutator",
        [
            lambda d: d["invariants"][0].__setitem__("text", "FORGED INVARIANT"),
            lambda d: d.__setitem__("combined_digest", "0" * 64),
            lambda d: d.__setitem__("capsule_id", "f" * 64),
            lambda d: d.pop("covered_files_sha256"),
        ],
        ids=["modified_invariant", "modified_combined_digest", "modified_capsule_id", "missing_required_field"],
    )
    def test_tampered_fail_closed(self, tmp_path: Path, mutator: Any) -> None:
        capsule = _build_sample_capsule(tmp_path)
        tampered = capsule.to_dict()
        mutator(tampered)

        verified = verify_shift_capsule(tampered, base_dir=tmp_path, now=_BASE_NOW)

        assert verified.freshness_status == "tampered"

    def test_save_and_load_round_trip(self, tmp_path: Path) -> None:
        capsule = _build_sample_capsule(tmp_path)
        out = tmp_path / "capsule.json"
        save_shift_capsule(out, capsule)

        reloaded = load_shift_capsule(out)
        verified = verify_shift_capsule(reloaded, base_dir=tmp_path, now=_BASE_NOW)

        assert reloaded.capsule_id == capsule.capsule_id
        assert verified.freshness_status == "fresh"


class TestSynthesizeHandoffCapsule:
    def test_intent_items_prioritized_and_prefixed(self, tmp_path: Path) -> None:
        file_a, file_b = _make_workspace(tmp_path)

        result = synthesize_handoff_capsule(
            scope_id="wv3-intent",
            wave_id="wave-3",
            git_head_sha=_GIT_HEAD,
            covered_files=[file_a, file_b],
            base_dir=tmp_path,
            intent_items=[
                "Preserve zero-compaction handoff",
                {"text": "[INTENT] Keep S0 fail-closed", "depends_on": [file_a]},
            ],
            invariants=[{"text": "Regular invariant", "depends_on": [file_b]}],
            verified_receipts=[{"cmd": "pytest -q", "exit_code": 0, "depends_on": [file_a]}],
            blackboard_pointers=["board:#2"],
            now=_BASE_NOW,
        )

        assert isinstance(result, ShiftHandoffSynthesisResult)
        assert result.preserved_intent_count == 2
        assert result.preserved_invariant_count == 3
        assert result.capsule.invariants[0]["text"] == "[INTENT] Preserve zero-compaction handoff"
        assert result.capsule.invariants[1]["text"] == "[INTENT] Keep S0 fail-closed"
        assert result.capsule.invariants[2]["text"] == "Regular invariant"
        assert "[INTENT] Preserve zero-compaction handoff" in result.injection
        assert "[INTENT] Keep S0 fail-closed" in result.injection
        assert result.overflow_pointer is None
        assert result.lossless is True

        payload = result.to_dict()
        assert payload["handoff_digest"] == result.handoff_digest
        assert payload["lossless"] is True

    def test_deduplicates_preserving_order(self, tmp_path: Path) -> None:
        file_a, file_b = _make_workspace(tmp_path)

        result = synthesize_handoff_capsule(
            scope_id="wv3-dedup",
            wave_id="wave-3",
            git_head_sha=_GIT_HEAD,
            covered_files=[file_a, file_b],
            base_dir=tmp_path,
            invariants=[
                {"text": "First invariant", "depends_on": [file_a]},
                {"text": "Second invariant", "depends_on": [file_b]},
                {"text": "First invariant", "depends_on": [file_a]},
            ],
            verified_receipts=[
                {"cmd": "pytest alpha", "exit_code": 0, "depends_on": [file_a]},
                {"cmd": "pytest beta", "exit_code": 0, "depends_on": [file_b]},
                {"cmd": "pytest alpha", "exit_code": 0, "depends_on": [file_a]},
            ],
            blackboard_pointers=["ptr:1", "ptr:2", "ptr:1", "ptr:3"],
            now=_BASE_NOW,
        )

        assert [i["text"] for i in result.capsule.invariants] == [
            "First invariant",
            "Second invariant",
        ]
        assert [r["cmd"] for r in result.capsule.verified_receipts] == [
            "pytest alpha",
            "pytest beta",
        ]
        assert result.capsule.blackboard_pointers == ["ptr:1", "ptr:2", "ptr:3"]
        assert result.preserved_invariant_count == 2
        assert result.preserved_receipt_count == 2
        assert result.preserved_pointer_count == 3

    def test_injection_strictly_bounded_by_min_max_chars(self, tmp_path: Path) -> None:
        file_a, file_b = _make_workspace(tmp_path)
        many_invariants = [
            {"text": f"Invariant {idx}: " + ("x" * 100), "depends_on": [file_a]}
            for idx in range(30)
        ]

        small_cap = synthesize_handoff_capsule(
            scope_id="wv3-bound-small",
            wave_id="wave-3",
            git_head_sha=_GIT_HEAD,
            covered_files=[file_a, file_b],
            base_dir=tmp_path,
            invariants=many_invariants,
            max_chars=300,
            now=_BASE_NOW,
        )
        assert len(small_cap.injection) <= 300

        large_cap = synthesize_handoff_capsule(
            scope_id="wv3-bound-large",
            wave_id="wave-3",
            git_head_sha=_GIT_HEAD,
            covered_files=[file_a, file_b],
            base_dir=tmp_path,
            invariants=many_invariants,
            max_chars=MAX_CAPSULE_CHARS + 5000,
            now=_BASE_NOW,
        )
        assert len(large_cap.injection) <= MAX_CAPSULE_CHARS
        assert len(render_capsule_injection(large_cap.capsule, max_chars=MAX_CAPSULE_CHARS + 1000)) <= MAX_CAPSULE_CHARS

    def test_overflow_with_archive_path_is_lossless_and_recoverable(self, tmp_path: Path) -> None:
        file_a, file_b = _make_workspace(tmp_path)
        archive_path = tmp_path / "archive" / "handoff.json"
        invariants = [
            {"text": f"Preserved invariant #{idx} " + ("detail " * 8), "depends_on": [file_a]}
            for idx in range(15)
        ]
        receipts = [
            {"cmd": f"pytest tests/test_case_{idx}.py", "exit_code": 0, "depends_on": [file_b]}
            for idx in range(8)
        ]

        result = synthesize_handoff_capsule(
            scope_id="wv3-overflow-archive",
            wave_id="wave-3",
            git_head_sha=_GIT_HEAD,
            covered_files=[file_a, file_b],
            base_dir=tmp_path,
            invariants=invariants,
            verified_receipts=receipts,
            blackboard_pointers=["board:#99"],
            archive_path=archive_path,
            max_chars=260,
            now=_BASE_NOW,
        )

        assert len(result.injection) <= 260
        assert result.overflow_pointer is not None
        assert result.lossless is True
        assert archive_path.is_file()

        reloaded = load_shift_capsule(archive_path)
        verified = verify_shift_capsule(reloaded, base_dir=tmp_path, now=_BASE_NOW)
        assert verified.freshness_status == "fresh"
        assert len(verified.invariants) == len(invariants)
        assert len(verified.verified_receipts) == len(receipts)
        assert verified.blackboard_pointers == ["board:#99"]

    def test_overflow_without_archive_path_sets_pointer_and_not_lossless(self, tmp_path: Path) -> None:
        file_a, file_b = _make_workspace(tmp_path)
        invariants = [
            {"text": f"Overflow invariant #{idx} " + ("payload " * 8), "depends_on": [file_a]}
            for idx in range(15)
        ]

        result = synthesize_handoff_capsule(
            scope_id="wv3-overflow-no-archive",
            wave_id="wave-3",
            git_head_sha=_GIT_HEAD,
            covered_files=[file_a, file_b],
            base_dir=tmp_path,
            invariants=invariants,
            max_chars=260,
            now=_BASE_NOW,
        )

        assert len(result.injection) <= 260
        assert result.overflow_pointer is not None
        assert result.lossless is False

    def test_carry_forward_from_partial_stale_keeps_only_non_stale_items(self, tmp_path: Path) -> None:
        previous = _build_sample_capsule(tmp_path)
        file_a = tmp_path / "pkg" / "alpha.py"
        file_b = tmp_path / "pkg" / "beta.py"
        file_a.write_text("VALUE = 42\n", encoding="utf-8")

        result = synthesize_handoff_capsule(
            scope_id="wv3-carry",
            wave_id="wave-4",
            git_head_sha=_GIT_HEAD,
            covered_files=[file_a, file_b],
            base_dir=tmp_path,
            previous_capsule=previous,
            now=_BASE_NOW,
        )

        assert result.quarantined_previous_status is None
        assert result.carried_forward_count > 0

        inv_texts = {inv["text"] for inv in result.capsule.invariants}
        assert "Beta invariant holds" in inv_texts
        assert "Alpha invariant holds" not in inv_texts

        rec_cmds = {rec["cmd"] for rec in result.capsule.verified_receipts}
        assert "pytest tests/test_beta.py" in rec_cmds
        assert "pytest tests/test_alpha.py" not in rec_cmds
        assert "board:#10" in result.capsule.blackboard_pointers
        assert "board:#11" in result.capsule.blackboard_pointers

    @pytest.mark.parametrize("bad_kind", ["tampered", "expired"])
    def test_carry_forward_quarantines_tampered_and_expired_previous(
        self,
        tmp_path: Path,
        bad_kind: str,
    ) -> None:
        previous = _build_sample_capsule(tmp_path)
        file_a = tmp_path / "pkg" / "alpha.py"
        file_b = tmp_path / "pkg" / "beta.py"

        if bad_kind == "tampered":
            bad_prev: ShiftCapsuleV1 | dict[str, Any] = previous.to_dict()
            bad_prev["invariants"][0]["text"] = "CORRUPTED"
            eval_now = _BASE_NOW
        else:
            bad_prev = previous
            eval_now = _EXPIRED_NOW

        result = synthesize_handoff_capsule(
            scope_id="wv3-quarantine",
            wave_id="wave-4",
            git_head_sha=_GIT_HEAD,
            covered_files=[file_a, file_b],
            base_dir=tmp_path,
            previous_capsule=bad_prev,
            now=eval_now,
        )

        assert result.quarantined_previous_status == bad_kind
        assert result.carried_forward_count == 0
        assert result.capsule.invariants == []
        assert result.capsule.verified_receipts == []
        assert any(
            ptr.startswith(f"quarantined_previous:{bad_kind}:")
            for ptr in result.capsule.blackboard_pointers
        )


class TestThreeGearVerification:
    def test_fail_closed_on_tampered_and_expired_skips_s1_and_s2(self, tmp_path: Path) -> None:
        capsule = _build_sample_capsule(tmp_path)
        tampered = capsule.to_dict()
        tampered["combined_digest"] = "1" * 64

        s1_calls = 0
        s2_calls = 0

        def s1_stub(payload: dict[str, Any]) -> dict[str, Any]:
            nonlocal s1_calls
            s1_calls += 1
            return {"decision": "act", "confidence": 0.99}

        def s2_stub(payload: dict[str, Any]) -> dict[str, Any]:
            nonlocal s2_calls
            s2_calls += 1
            return {"status": "approved"}

        tampered_res = verify_handoff_three_gear(
            tampered,
            base_dir=tmp_path,
            now=_BASE_NOW,
            s1_verifier=s1_stub,
            s2_healer=s2_stub,
        )
        assert isinstance(tampered_res, ThreeGearVerificationResult)
        assert tampered_res.s0_status == "tampered"
        assert tampered_res.overall_status == "rejected"
        assert tampered_res.s1_decision == "skipped_tampered"
        assert tampered_res.s2_status == "skipped_tampered"
        assert tampered_res.s2_invoked is False
        assert tampered_res.gears_executed == ("S0",)

        expired_res = verify_handoff_three_gear(
            capsule,
            base_dir=tmp_path,
            now=_EXPIRED_NOW,
            s1_verifier=s1_stub,
            s2_healer=s2_stub,
        )
        assert expired_res.s0_status == "expired"
        assert expired_res.overall_status == "rejected"
        assert expired_res.s1_decision == "skipped_expired"
        assert expired_res.s2_status == "skipped_expired"
        assert expired_res.s2_invoked is False
        assert expired_res.gears_executed == ("S0",)
        assert s1_calls == 0
        assert s2_calls == 0

    def test_fresh_plus_s1_act_verifies_without_s2(self, tmp_path: Path) -> None:
        capsule = _build_sample_capsule(tmp_path)
        s2_called = False

        def s1_stub(payload: dict[str, Any]) -> dict[str, Any]:
            assert payload["s0_status"] == "fresh"
            return {"decision": "act", "confidence": 0.95, "rationale": "all checks fresh"}

        def s2_stub(payload: dict[str, Any]) -> dict[str, Any]:
            nonlocal s2_called
            s2_called = True
            return {"status": "approved"}

        res = verify_handoff_three_gear(
            capsule,
            base_dir=tmp_path,
            now=_BASE_NOW,
            s1_verifier=s1_stub,
            s2_healer=s2_stub,
        )

        assert res.overall_status == "verified"
        assert res.s0_status == "fresh"
        assert res.s1_decision == "act"
        assert res.s2_status == "not_needed"
        assert res.s2_invoked is False
        assert res.gears_executed == ("S0", "S1")
        assert s2_called is False

    def test_fresh_plus_s1_escalate_and_s2_unavailable_never_flattens_to_verified(
        self,
        tmp_path: Path,
    ) -> None:
        capsule = _build_sample_capsule(tmp_path)

        res = verify_handoff_three_gear(
            capsule,
            base_dir=tmp_path,
            now=_BASE_NOW,
            s1_verifier=lambda _payload: {"decision": "escalate", "confidence": 0.4},
            s2_healer=None,
            allow_live_s2=False,
        )

        assert res.overall_status == "escalated"
        assert res.overall_status != "verified"
        assert res.s1_decision == "escalate"
        assert res.s2_status == "unavailable"
        assert res.gears_executed == ("S0", "S1")

    def test_partial_stale_triggers_s2_even_when_s1_acts(self, tmp_path: Path) -> None:
        capsule = _build_sample_capsule(tmp_path)
        (tmp_path / "pkg" / "alpha.py").write_text("VALUE = 7\n", encoding="utf-8")
        s2_seen: list[dict[str, Any]] = []

        def s2_stub(payload: dict[str, Any]) -> dict[str, Any]:
            s2_seen.append(payload)
            return {"status": "approved", "healing_actions": ["accepted_partial_stale"]}

        res = verify_handoff_three_gear(
            capsule,
            base_dir=tmp_path,
            now=_BASE_NOW,
            s1_verifier=lambda _payload: {"decision": "act", "confidence": 0.9},
            s2_healer=s2_stub,
        )

        assert len(s2_seen) == 1
        assert s2_seen[0]["s0_status"] == "partial_stale"
        assert s2_seen[0]["stale_files"] == ["pkg/alpha.py"]
        assert res.s0_status == "partial_stale"
        assert res.s2_invoked is True
        assert res.s2_status == "approved"
        assert res.overall_status == "partial_stale"
        assert res.gears_executed == ("S0", "S1", "S2")

    def test_s2_healed_valid_capsule_reverified_by_s0(self, tmp_path: Path) -> None:
        capsule = _build_sample_capsule(tmp_path)
        file_a = tmp_path / "pkg" / "alpha.py"
        file_b = tmp_path / "pkg" / "beta.py"
        file_a.write_text("VALUE = 123\n", encoding="utf-8")

        rebuilt = build_shift_capsule(
            scope_id="wv3-scope",
            wave_id="wave-3",
            git_head_sha=_GIT_HEAD,
            covered_files=[file_a, file_b],
            base_dir=tmp_path,
            verified_receipts=[
                {"cmd": "pytest tests/test_beta.py", "exit_code": 0, "depends_on": [file_b]},
            ],
            invariants=[
                {"text": "Beta invariant holds", "depends_on": [file_b]},
            ],
            blackboard_pointers=["board:#12"],
            ttl_seconds=3600.0,
            now=_BASE_NOW,
        )

        res = verify_handoff_three_gear(
            capsule,
            base_dir=tmp_path,
            now=_BASE_NOW,
            s1_verifier=lambda _payload: {"decision": "escalate", "confidence": 0.5},
            s2_healer=lambda _payload: {
                "status": "healed",
                "healed_capsule": rebuilt,
                "healing_actions": ["rebuilt_against_updated_alpha"],
            },
        )

        assert res.overall_status == "healed"
        assert res.s2_status == "healed"
        assert res.s2_invoked is True
        assert res.gears_executed == ("S0", "S1", "S2")
        assert res.capsule.capsule_id == rebuilt.capsule_id
        assert res.capsule.freshness_status == "fresh"

    def test_s2_healed_with_tampered_capsule_is_rejected_by_s0(self, tmp_path: Path) -> None:
        capsule = _build_sample_capsule(tmp_path)
        tampered_healed = capsule.to_dict()
        tampered_healed["invariants"][0]["text"] = "SNEAKY TAMPER"

        res = verify_handoff_three_gear(
            capsule,
            base_dir=tmp_path,
            now=_BASE_NOW,
            s1_verifier=lambda _payload: {"decision": "escalate", "confidence": 0.3},
            s2_healer=lambda _payload: {
                "status": "healed",
                "healed_capsule": tampered_healed,
                "healing_actions": ["attempted_heal"],
            },
        )

        assert res.overall_status == "rejected"
        assert res.s2_status == "rejected"
        assert res.s2_invoked is True
        assert res.gears_executed == ("S0", "S1", "S2")

    def test_synthesize_integrates_three_gear_verification(self, tmp_path: Path) -> None:
        file_a, file_b = _make_workspace(tmp_path)

        result = synthesize_handoff_capsule(
            scope_id="wv3-integrated",
            wave_id="wave-3",
            git_head_sha=_GIT_HEAD,
            covered_files=[file_a, file_b],
            base_dir=tmp_path,
            intent_items=["Verify synthesized handoff end-to-end"],
            verified_receipts=[{"cmd": "pytest -q", "exit_code": 0, "depends_on": [file_a]}],
            now=_BASE_NOW,
            verify_three_gear=True,
            s1_verifier=lambda payload: {
                "decision": "act",
                "confidence": 0.98,
                "rationale": f"verified {payload['scope_id']}",
            },
        )

        assert result.verification is not None
        assert isinstance(result.verification, ThreeGearVerificationResult)
        assert result.verification.overall_status == "verified"
        assert result.verification.s0_status == "fresh"
        assert result.verification.s1_decision == "act"
        assert result.verification.s2_status == "not_needed"
        assert result.verification.gears_executed == ("S0", "S1")
        assert result.to_dict()["verification"]["overall_status"] == "verified"
