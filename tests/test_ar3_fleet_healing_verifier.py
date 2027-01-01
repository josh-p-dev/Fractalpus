"""Behavioral tests for the fleet SmartScript self-healing verifier (#8054)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import fleet_healing_verifier as fhv
from fractalpus.smartscripts import ops_pack


def _make_sealed_pack(
    *,
    skill_id: str = "ops-self-heal-check",
    pack_id: str | None = None,
    steps: list[dict[str, Any]] | None = None,
    seal_override: str | None = None,
    omit_seal: bool = False,
) -> dict[str, Any]:
    pack: dict[str, Any] = {
        "id": pack_id or skill_id,
        "skill_id": skill_id,
        "steps": steps
        if steps is not None
        else [
            {"id": "step_a", "action": "probe_state", "next": "step_b"},
            {"id": "step_b", "action": "verify_seal", "depends_on": ["step_a"]},
        ],
    }
    if not omit_seal:
        pack["seal_sha256"] = (
            seal_override
            if seal_override is not None
            else fhv.compute_pack_seal_sha256(pack)
        )
    return pack


def test_valid_sealed_packs_pass_and_emit_atomic_receipt(tmp_path: Path) -> None:
    pack1 = _make_sealed_pack(skill_id="alpha-heal")
    pack2 = _make_sealed_pack(skill_id="beta-heal")
    receipt_path = tmp_path / "receipts" / "fleet_healing.json"

    report = fhv.verify_fleet_smartscripts_healing(
        [pack1, pack2],
        dry_run_fn=lambda p: {
            "ok": True,
            "healthy": True,
            "exit_code": 0,
            "skill_id": p["skill_id"],
        },
        receipt_path=receipt_path,
    )

    assert report.passed is True
    assert report.pack_count == 2
    assert report.passed_count == 2
    assert report.failed_count == 0
    assert report.tampered_seals == 0
    assert report.missing_skill_id == 0
    assert report.degraded_steps == 0
    assert report.dry_run_failures == 0

    assert receipt_path.is_file()
    data = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert data["schema_version"] == fhv.RECEIPT_SCHEMA_VERSION
    assert data["passed"] is True
    assert data["failure_counts"] == {
        "tampered_seals": 0,
        "missing_skill_id": 0,
        "degraded_steps": 0,
        "dry_run_failures": 0,
    }
    assert len(data["verdicts"]) == 2
    assert all(v["passed"] is True for v in data["verdicts"])


@pytest.mark.parametrize(
    ("pack_kwargs", "expected_reason"),
    [
        ({"omit_seal": True}, "missing_seal_sha256"),
        ({"seal_override": "not-a-hex-digest"}, "malformed_seal_sha256"),
        ({"seal_override": "0" * 64}, "tampered_seal_sha256"),
    ],
)
def test_bad_sha256_seal_fails_closed(
    pack_kwargs: dict[str, Any],
    expected_reason: str,
) -> None:
    pack = _make_sealed_pack(**pack_kwargs)
    report = fhv.verify_fleet_smartscripts_healing([pack])

    assert report.passed is False
    assert report.tampered_seals == 1
    assert report.verdicts[0].seal_ok is False
    assert expected_reason in report.verdicts[0].reasons


@pytest.mark.parametrize("bad_skill_id", ["", "   ", "unknown", "n/a", "NULL"])
def test_missing_or_placeholder_skill_id_fails_closed(bad_skill_id: str) -> None:
    pack = _make_sealed_pack(skill_id=bad_skill_id, pack_id="bad-attr-pack")
    report = fhv.verify_fleet_smartscripts_healing([pack])

    assert report.passed is False
    assert report.missing_skill_id == 1
    assert report.verdicts[0].attribution_ok is False
    assert "missing_or_placeholder_skill_id" in report.verdicts[0].reasons


@pytest.mark.parametrize(
    ("steps", "reason_prefix"),
    [
        (
            [{"id": "s1", "action": "run_x", "status": "degraded"}],
            "degraded_step_status:s1:degraded",
        ),
        (
            [{"id": "s1"}],
            "missing_step_action:s1",
        ),
        (
            [
                {"id": "dup", "action": "run_a"},
                {"id": "dup", "action": "run_b"},
            ],
            "duplicate_step_id:dup",
        ),
        (
            [{"id": "s1", "action": "run_a", "depends_on": ["missing_step"]}],
            "broken_step_ref:s1:depends_on->missing_step",
        ),
        (
            [{"id": "s1", "action": "run_a", "next": "ghost_step"}],
            "broken_step_ref:s1:next->ghost_step",
        ),
    ],
)
def test_degraded_or_broken_steps_fail_closed(
    steps: list[dict[str, Any]],
    reason_prefix: str,
) -> None:
    pack = _make_sealed_pack(steps=steps)
    report = fhv.verify_fleet_smartscripts_healing([pack])

    assert report.passed is False
    assert report.degraded_steps == 1
    assert report.verdicts[0].steps_ok is False
    assert reason_prefix in report.verdicts[0].reasons


def test_dry_run_parity_failures_fail_closed() -> None:
    pack = _make_sealed_pack(skill_id="parity-pack")

    def _nonzero_exit(_p: Any) -> dict[str, Any]:
        return {"ok": True, "healthy": True, "exit_code": 2, "skill_id": "parity-pack"}

    def _unhealthy(_p: Any) -> dict[str, Any]:
        return {"ok": True, "healthy": False, "exit_code": 0, "skill_id": "parity-pack"}

    def _mismatch(_p: Any) -> dict[str, Any]:
        return {"ok": True, "healthy": True, "exit_code": 0, "skill_id": "other-pack"}

    def _boom(_p: Any) -> dict[str, Any]:
        raise RuntimeError("boom")

    for fn, expected_substr in (
        (_nonzero_exit, "dry_run_nonzero_exit_code:2"),
        (_unhealthy, "dry_run_healthy_false"),
        (_mismatch, "dry_run_skill_id_mismatch"),
        (_boom, "dry_run_exception:RuntimeError:boom"),
    ):
        report = fhv.verify_fleet_smartscripts_healing([pack], dry_run_fn=fn)
        assert report.passed is False
        assert report.dry_run_failures == 1
        assert report.verdicts[0].dry_run_ok is False
        assert any(expected_substr in r for r in report.verdicts[0].reasons)


def test_receipt_write_uses_atomic_write_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Path] = []
    real_atomic = fhv.atomic_write_text

    def _spy(path: Path | str, text: str, encoding: str = "utf-8") -> None:
        calls.append(Path(path))
        real_atomic(path, text, encoding=encoding)

    monkeypatch.setattr(fhv, "atomic_write_text", _spy)
    receipt_path = tmp_path / "atomic_receipt.json"
    pack = _make_sealed_pack(skill_id="atomic-pack")

    report = fhv.verify_fleet_smartscripts_healing([pack], receipt_path=receipt_path)
    assert report.passed is True
    assert calls == [receipt_path]
    loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert loaded["passed"] is True
    assert loaded["pack_count"] == 1


def test_ops_pack_direct_wiring_and_backward_compatibility(tmp_path: Path) -> None:
    # Backward compatibility of exported checklists and IDs
    assert "self-heal-and-verify" in ops_pack.OPS_SMARTSCRIPT_IDS
    assert len(ops_pack.SELF_HEAL_AND_VERIFY_CHECKLIST) >= 4
    assert len(ops_pack.RELEASE_LIVE_VERIFY_CHECKLIST) >= 6

    # Default dry-run remains backward compatible
    default_res = ops_pack.run_self_heal_and_verify(repo_root=tmp_path, dry_run=True)
    assert default_res["healthy"] is True
    assert default_res["gears"]["S0"]["fleet_healing"]["passed"] is True

    # Sealed pack wired directly through run_fleet_healing_verify
    good_pack = _make_sealed_pack(skill_id="wired-good")
    bad_pack = _make_sealed_pack(skill_id="wired-bad", seal_override="f" * 64)
    receipt_path = tmp_path / "ops_receipt.json"

    good_report = ops_pack.run_fleet_healing_verify(
        packs=[good_pack],
        receipt_path=receipt_path,
    )
    assert good_report.passed is True
    assert receipt_path.is_file()

    # Failing pack propagates healthy=False through run_self_heal_and_verify
    bad_res = ops_pack.run_self_heal_and_verify(
        repo_root=tmp_path,
        dry_run=True,
        fleet_healing_packs=[bad_pack],
    )
    assert bad_res["healthy"] is False
    assert bad_res["gears"]["S0"]["fleet_healing"]["failure_counts"]["tampered_seals"] == 1
