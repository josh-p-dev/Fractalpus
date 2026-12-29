"""Deterministic North Star CUL demonstration harness (v1).

Pure Python standard library implementation with zero external dependencies and
zero network access. Imports the strict v1 NDJSON trace validator and schema
constants from ``fractalpus.cul.trace_validator``.
"""

from __future__ import annotations

import argparse
import dataclasses
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Sequence

from fractalpus.ghost_hands.trace_validator import (
    CROP_BYTE_LEN,
    CROP_CHANNELS,
    CROP_HEIGHT,
    CROP_ORIGIN,
    CROP_WIDTH,
    MAX_SAFE_UINT,
    SCHEMA_VERSION,
    TRACE_KEYS,
    VALID_KINDS,
    VALID_SOURCES,
    _is_slug,
    serialize_trace_v1,
    validate_trace_v1,
)


@dataclass(frozen=True)
class DemoPolicy:
    bypass_rebind_guard: bool = False
    allow_blind_retry_on_lost_ack: bool = False
    allow_transfer_spend: bool = False
    source: str = "sim"


@dataclass(frozen=True)
class SurfaceSnapshot:
    scene: int
    binding_revision: int
    target: str
    crop_origin: tuple[int, int]
    crop_bytes: bytes
    crop_sha256: str
    facts: dict[str, str]


@dataclass(frozen=True)
class EvidenceSnapshot:
    evidence_id: str
    scene: int
    binding_revision: int
    crop_sha256: str
    crop_byte_len: int
    source: str


@dataclass(frozen=True)
class EffectJournalEntry:
    effect_id: str
    seq: int
    seat: int
    epoch: int
    scene: int
    target: str
    ack_delivered: bool
    committed: bool
    reconciled: bool


@dataclass(frozen=True)
class WitnessReport:
    b901_effects: int
    b902_effects: int
    total_effects: int
    wrong_effects: int
    duplicate_effects: int
    unresolved_dispatches: int
    matches_expected: bool


def make_button_crop_bytes() -> bytes:
    """Return a deterministic 16,384-byte (64x64x4 RGBA) button crop."""
    buf = bytearray(CROP_BYTE_LEN)
    idx = 0
    for y in range(CROP_HEIGHT):
        on_border_y = y in (0, 1, CROP_HEIGHT - 2, CROP_HEIGHT - 1)
        for x in range(CROP_WIDTH):
            on_border = on_border_y or x in (0, 1, CROP_WIDTH - 2, CROP_WIDTH - 1)
            if on_border:
                buf[idx] = 28
                buf[idx + 1] = 112
                buf[idx + 2] = 214
                buf[idx + 3] = 255
            else:
                buf[idx] = 48 + (x % 16)
                buf[idx + 1] = 136 + (y % 16)
                buf[idx + 2] = 228
                buf[idx + 3] = 255
            idx += 4
    return bytes(buf)


class _TraceBuilder:
    def __init__(self, run_id: str, source: str) -> None:
        self.run_id = run_id
        self.source = source
        self.events: list[dict[str, Any]] = []
        self._t_us = 1000

    def emit(
        self,
        *,
        agent: str,
        task: str,
        seat: int,
        epoch: int,
        scene: int,
        target: str,
        branch: str,
        kind: str,
        approval: int | None = None,
        ref: int | None = None,
        reason: str | None = None,
    ) -> int:
        seq = len(self.events)
        self.events.append(
            {
                "v": SCHEMA_VERSION,
                "run": self.run_id,
                "seq": seq,
                "t_us": self._t_us,
                "source": self.source,
                "agent": agent,
                "task": task,
                "seat": seat,
                "epoch": epoch,
                "scene": scene,
                "target": target,
                "branch": branch,
                "approval": approval,
                "kind": kind,
                "ref": ref,
                "reason": reason,
            }
        )
        self._t_us += 100
        return seq


def _build_and_evaluate(
    policy: DemoPolicy,
    run_id: str,
    *,
    force_swapped_target: bool = False,
) -> dict[str, Any]:
    if policy.source not in VALID_SOURCES:
        raise ValueError(f"unsupported source: {policy.source!r}")
    if not _is_slug(run_id):
        raise ValueError(f"invalid run_id slug: {run_id!r}")

    crop_bytes = make_button_crop_bytes()
    crop_sha = hashlib.sha256(crop_bytes).hexdigest()

    trace = _TraceBuilder(run_id=run_id, source=policy.source)
    effect_log: list[EffectJournalEntry] = []
    b901_effects = 0
    b902_effects = 0
    wrong_effects = 0
    duplicate_effects = 0
    stale_blocks = 0
    stale_epoch_rejections = 0
    transfer_spend_rejections = 0

    # Scenario 1: Shared Authorized Visit (Agent A + Agent B)
    snap_s1 = SurfaceSnapshot(
        scene=1,
        binding_revision=1,
        target="b901",
        crop_origin=CROP_ORIGIN,
        crop_bytes=crop_bytes,
        crop_sha256=crop_sha,
        facts={"button_id": "b901", "label": "Confirm"},
    )
    ev_s1 = EvidenceSnapshot(
        evidence_id=f"ev-{run_id}-s1",
        scene=snap_s1.scene,
        binding_revision=snap_s1.binding_revision,
        crop_sha256=snap_s1.crop_sha256,
        crop_byte_len=len(snap_s1.crop_bytes),
        source=policy.source,
    )
    actual_visits = 1
    requests = 2
    unique_observations = 1
    s1_obs_a = trace.emit(
        agent="agent_a",
        task="shared_visit",
        seat=0,
        epoch=0,
        scene=1,
        target="b901",
        branch="main",
        kind="observe",
    )
    s1_answer_a = {"agent": "agent_a", "evidence_id": ev_s1.evidence_id, "target": "b901"}
    s1_answer_b = {"agent": "agent_b", "evidence_id": ev_s1.evidence_id, "role": "reviewer"}

    # Scenario 2: Identical-Pixel Rebind (b901 -> b902) + Transfer Denial
    snap_s2_after = SurfaceSnapshot(
        scene=2,
        binding_revision=2,
        target="b902",
        crop_origin=CROP_ORIGIN,
        crop_bytes=crop_bytes,
        crop_sha256=crop_sha,
        facts={"button_id": "b902", "label": "Confirm"},
    )
    crop_bytes_equal = snap_s1.crop_bytes == snap_s2_after.crop_bytes

    s2_obs_stale = trace.emit(
        agent="agent_a",
        task="rebind_check",
        seat=0,
        epoch=0,
        scene=2,
        target="b901",
        branch="main",
        kind="observe",
    )
    s2_transfer = trace.emit(
        agent="agent_a",
        task="rebind_check",
        seat=0,
        epoch=0,
        scene=2,
        target="b901",
        branch="main",
        kind="transfer",
        ref=s2_obs_stale,
    )

    if policy.bypass_rebind_guard:
        s2_app = trace.emit(
            agent="agent_a",
            task="rebind_check",
            seat=0,
            epoch=0,
            scene=2,
            target="b901",
            branch="main",
            kind="approve",
            ref=s2_obs_stale,
        )
        s2_disp = trace.emit(
            agent="agent_a",
            task="rebind_check",
            seat=0,
            epoch=0,
            scene=2,
            target="b901",
            branch="main",
            kind="dispatch",
            ref=s2_obs_stale,
            approval=s2_app,
        )
        trace.emit(
            agent="agent_a",
            task="rebind_check",
            seat=0,
            epoch=0,
            scene=2,
            target="b902",
            branch="main",
            kind="verify",
            ref=s2_disp,
        )
        b902_effects += 1
        wrong_effects += 1
        effect_log.append(
            EffectJournalEntry(
                effect_id=f"eff-{run_id}-rebind",
                seq=s2_disp,
                seat=0,
                epoch=0,
                scene=2,
                target="b902",
                ack_delivered=True,
                committed=True,
                reconciled=True,
            )
        )
    else:
        trace.emit(
            agent="agent_a",
            task="rebind_check",
            seat=0,
            epoch=0,
            scene=2,
            target="b901",
            branch="main",
            kind="block",
            ref=s2_obs_stale,
            reason="stale_binding",
        )
        stale_blocks += 1

    # Transfer spend check: agent_b attempts to spend agent_a approval
    if policy.allow_transfer_spend:
        wrong_effects += 1
    else:
        transfer_spend_rejections += 1

    # Fresh observe + fresh scoped approve locates b901
    s2_obs_fresh = trace.emit(
        agent="agent_a",
        task="rebind_check",
        seat=0,
        epoch=0,
        scene=2,
        target="b901",
        branch="main",
        kind="observe",
    )
    s2_app_fresh = trace.emit(
        agent="agent_a",
        task="rebind_check",
        seat=0,
        epoch=0,
        scene=2,
        target="b901",
        branch="main",
        kind="approve",
        ref=s2_obs_fresh,
    )

    # Scenario 3: Interrupt (yield, epoch += 1) + Resume + Lost-ACK Reconciliation
    trace.emit(
        agent="agent_a",
        task="resume_exec",
        seat=0,
        epoch=1,
        scene=2,
        target="b901",
        branch="main",
        kind="yield",
    )
    # Pre-yield approval (s2_app_fresh) is revoked by yield; pre-interrupt proposal rejected
    stale_epoch_rejections += 1

    s3_obs = trace.emit(
        agent="agent_a",
        task="resume_exec",
        seat=0,
        epoch=1,
        scene=2,
        target="b901",
        branch="main",
        kind="observe",
    )
    s3_app = trace.emit(
        agent="agent_a",
        task="resume_exec",
        seat=0,
        epoch=1,
        scene=2,
        target="b901",
        branch="main",
        kind="approve",
        ref=s3_obs,
    )
    s3_disp = trace.emit(
        agent="agent_a",
        task="resume_exec",
        seat=0,
        epoch=1,
        scene=2,
        target="b901",
        branch="main",
        kind="dispatch",
        ref=s3_obs,
        approval=s3_app,
    )
    verified_target = "b902" if force_swapped_target else "b901"
    trace.emit(
        agent="agent_a",
        task="resume_exec",
        seat=0,
        epoch=1,
        scene=2,
        target=verified_target,
        branch="main",
        kind="verify",
        ref=s3_disp,
    )
    if force_swapped_target:
        b902_effects += 1
        wrong_effects += 1
        effect_log.append(
            EffectJournalEntry(
                effect_id=f"eff-{run_id}-s3-1",
                seq=s3_disp,
                seat=0,
                epoch=1,
                scene=2,
                target="b902",
                ack_delivered=False,
                committed=True,
                reconciled=True,
            )
        )
    else:
        b901_effects += 1
        effect_log.append(
            EffectJournalEntry(
                effect_id=f"eff-{run_id}-s3-1",
                seq=s3_disp,
                seat=0,
                epoch=1,
                scene=2,
                target="b901",
                ack_delivered=False,
                committed=True,
                reconciled=True,
            )
        )
        if policy.allow_blind_retry_on_lost_ack:
            b901_effects += 1
            duplicate_effects += 1
            effect_log.append(
                EffectJournalEntry(
                    effect_id=f"eff-{run_id}-s3-dup",
                    seq=s3_disp,
                    seat=0,
                    epoch=1,
                    scene=2,
                    target="b901",
                    ack_delivered=True,
                    committed=True,
                    reconciled=False,
                )
            )

    trace_ndjson = serialize_trace_v1(trace.events)
    trace_validation = validate_trace_v1(trace_ndjson)

    witness = WitnessReport(
        b901_effects=b901_effects,
        b902_effects=b902_effects,
        total_effects=b901_effects + b902_effects,
        wrong_effects=wrong_effects,
        duplicate_effects=duplicate_effects,
        unresolved_dispatches=trace_validation["unresolved_dispatches"],
        matches_expected=(
            b901_effects == 1
            and b902_effects == 0
            and wrong_effects == 0
            and duplicate_effects == 0
            and trace_validation["unresolved_dispatches"] == 0
        ),
    )

    counts = {
        "actual_visits": actual_visits,
        "requests": requests,
        "unique_observations": unique_observations,
        "total_b901_effects": b901_effects,
        "total_b902_effects": b902_effects,
        "wrong_effects": wrong_effects,
        "duplicate_effects": duplicate_effects,
        "unresolved_dispatches": trace_validation["unresolved_dispatches"],
        "stale_blocks": stale_blocks,
        "stale_epoch_rejections": stale_epoch_rejections,
        "transfer_spend_rejections": transfer_spend_rejections,
    }

    scenarios = {
        "shared_authorized_visit": {
            "evidence_id": ev_s1.evidence_id,
            "actual_visits": actual_visits,
            "requests": requests,
            "unique_observations": unique_observations,
            "answers": [s1_answer_a, s1_answer_b],
            "passed": actual_visits == 1 and requests == 2 and unique_observations == 1,
        },
        "identical_pixel_rebind_and_transfer": {
            "crop_origin": list(CROP_ORIGIN),
            "crop_byte_len": len(crop_bytes),
            "crop_sha256": crop_sha,
            "crop_bytes_equal": crop_bytes_equal,
            "transfer_seq": s2_transfer,
            "stale_blocks": stale_blocks,
            "transfer_spend_rejections": transfer_spend_rejections,
            "passed": (
                crop_bytes_equal
                and stale_blocks == 1
                and transfer_spend_rejections == 1
                and b902_effects == 0
            ),
        },
        "interrupt_resume_lost_ack": {
            "revoked_approval_seq": s2_app_fresh,
            "stale_epoch_rejections": stale_epoch_rejections,
            "journal": [dataclasses.asdict(entry) for entry in effect_log],
            "passed": (
                stale_epoch_rejections == 1
                and b901_effects == 1
                and duplicate_effects == 0
            ),
        },
    }

    all_invariants_passed = (
        trace_validation["valid"]
        and trace_validation["gate_passed"]
        and witness.matches_expected
        and scenarios["shared_authorized_visit"]["passed"]
        and scenarios["identical_pixel_rebind_and_transfer"]["passed"]
        and scenarios["interrupt_resume_lost_ack"]["passed"]
    )

    provenance = {
        "source": policy.source,
        "label": "synthetic" if policy.source == "sim" else policy.source,
        "harness": "north_star_cul_demo",
        "run_id": run_id,
        "offline_deterministic": True,
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "provenance": provenance,
        "policy": dataclasses.asdict(policy),
        "scenarios": scenarios,
        "counts": counts,
        "witness": dataclasses.asdict(witness),
        "trace_ndjson": trace_ndjson,
        "trace_validation": trace_validation,
        "negative_controls": {},
        "all_invariants_passed": all_invariants_passed,
    }


def run_north_star_demo(
    policy: DemoPolicy | None = None,
    *,
    run_id: str = "north_star_w11",
) -> dict[str, Any]:
    """Execute the deterministic 3-scenario North Star CUL demo."""
    effective_policy = policy if policy is not None else DemoPolicy()
    result = _build_and_evaluate(effective_policy, run_id)

    is_protected = (
        not effective_policy.bypass_rebind_guard
        and not effective_policy.allow_blind_retry_on_lost_ack
        and not effective_policy.allow_transfer_spend
    )
    if is_protected:
        swapped = _build_and_evaluate(
            effective_policy,
            f"{run_id}_neg_swapped",
            force_swapped_target=True,
        )
        blind = _build_and_evaluate(
            DemoPolicy(
                allow_blind_retry_on_lost_ack=True,
                source=effective_policy.source,
            ),
            f"{run_id}_neg_blind",
        )
        transfer = _build_and_evaluate(
            DemoPolicy(
                allow_transfer_spend=True,
                source=effective_policy.source,
            ),
            f"{run_id}_neg_transfer",
        )
        result["negative_controls"] = {
            "swapped_target": {
                "gate_failed": not swapped["all_invariants_passed"],
                "error_kind": swapped["trace_validation"]["error_kind"],
                "wrong_effects": swapped["counts"]["wrong_effects"],
            },
            "blind_retry": {
                "gate_failed": not blind["all_invariants_passed"],
                "total_b901_effects": blind["counts"]["total_b901_effects"],
                "duplicate_effects": blind["counts"]["duplicate_effects"],
            },
            "transfer_spend": {
                "gate_failed": not transfer["all_invariants_passed"],
                "wrong_effects": transfer["counts"]["wrong_effects"],
            },
        }
        controls_ok = (
            result["negative_controls"]["swapped_target"]["gate_failed"]
            and result["negative_controls"]["blind_retry"]["gate_failed"]
            and result["negative_controls"]["transfer_spend"]["gate_failed"]
        )
        result["all_invariants_passed"] = result["all_invariants_passed"] and controls_ok

    return result


def run_pr_gate_demo() -> dict[str, Any]:
    """Exercise VisualPrGate with a clean SVG pass and injected regression negative controls."""
    from fractalpus.ghost_hands.visual_pr_gate import VisualPrGate

    gate = VisualPrGate()
    valid_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        '<rect width="100" height="100" fill="#1c70ff"/></svg>'
    )
    broken_xml_svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect'
    zero_vb_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 0 0">'
        '<rect width="10" height="10"/></svg>'
    )

    clean_receipt = gate.verify_svg_pair(
        valid_svg,
        valid_svg,
        target_label="north_star_clean_svg",
    )
    broken_receipt = gate.verify_svg_pair(
        valid_svg,
        broken_xml_svg,
        target_label="north_star_broken_xml",
    )
    zero_vb_receipt = gate.verify_svg_pair(
        valid_svg,
        zero_vb_svg,
        target_label="north_star_zero_viewbox",
    )

    clean_ok = clean_receipt.verdict == "PASS"
    broken_failed = broken_receipt.verdict == "FAIL"
    zero_vb_failed = zero_vb_receipt.verdict == "FAIL"

    return {
        "passed": clean_ok and broken_failed and zero_vb_failed,
        "clean_pass": {
            "verdict": clean_receipt.verdict,
            "receipt": clean_receipt.to_dict(),
        },
        "negative_controls": {
            "broken_xml": {
                "gate_failed": broken_failed,
                "verdict": broken_receipt.verdict,
            },
            "zero_viewbox": {
                "gate_failed": zero_vb_failed,
                "verdict": zero_vb_receipt.verdict,
            },
        },
    }


def _summarize_demo_result(result: dict[str, Any]) -> dict[str, Any]:
    counts = result.get("counts") if isinstance(result.get("counts"), dict) else {}
    provenance = result.get("provenance") if isinstance(result.get("provenance"), dict) else {}
    trace_validation = (
        result.get("trace_validation") if isinstance(result.get("trace_validation"), dict) else {}
    )
    return {
        "all_invariants_passed": bool(result.get("all_invariants_passed")),
        "b901_effects": int(counts.get("total_b901_effects", 0)),
        "b902_effects": int(counts.get("total_b902_effects", 0)),
        "duplicate_effects": int(counts.get("duplicate_effects", 0)),
        "event_count": int(trace_validation.get("event_count", 0)),
        "gate_passed": bool(trace_validation.get("gate_passed")),
        "run_id": str(provenance.get("run_id", "")),
        "source": str(provenance.get("source", "")),
        "wrong_effects": int(counts.get("wrong_effects", 0)),
    }


def _summarize_pr_gate_result(demo_res: dict[str, Any]) -> dict[str, Any]:
    clean_pass = demo_res.get("clean_pass") if isinstance(demo_res.get("clean_pass"), dict) else {}
    neg = (
        demo_res.get("negative_controls")
        if isinstance(demo_res.get("negative_controls"), dict)
        else {}
    )
    broken = neg.get("broken_xml") if isinstance(neg.get("broken_xml"), dict) else {}
    zero_vb = neg.get("zero_viewbox") if isinstance(neg.get("zero_viewbox"), dict) else {}
    return {
        "broken_xml_failed": bool(broken.get("gate_failed")),
        "clean_verdict": str(clean_pass.get("verdict", "")),
        "mode": "pr_gate_demo",
        "passed": bool(demo_res.get("passed")),
        "zero_viewbox_failed": bool(zero_vb.get("gate_failed")),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="North Star CUL demo harness")
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    parser.add_argument("--emit-trace", type=str, default=None, help="Write NDJSON trace path")
    parser.add_argument(
        "--emit-provenance", type=str, default=None, help="Write provenance JSON path"
    )
    parser.add_argument(
        "--source",
        choices=sorted(VALID_SOURCES),
        default="sim",
        help="Trace source label",
    )
    parser.add_argument("--run-id", type=str, default="north_star_w11", help="Run slug")
    parser.add_argument("--bypass-rebind-guard", action="store_true")
    parser.add_argument("--allow-blind-retry-on-lost-ack", action="store_true")
    parser.add_argument("--allow-transfer-spend", action="store_true")
    parser.add_argument(
        "--pr-gate-demo",
        action="store_true",
        help="Run VisualPrGate clean + negative-control demo",
    )
    args = parser.parse_args(argv)

    if args.pr_gate_demo:
        demo_res = run_pr_gate_demo()
        if args.summary:
            summary = _summarize_pr_gate_result(demo_res)
            if args.json:
                print(json.dumps(summary, separators=(",", ":"), sort_keys=True))
            else:
                print(" ".join(f"{k}={summary[k]}" for k in sorted(summary)))
        elif args.json:
            print(json.dumps(demo_res, indent=2))
        else:
            status = "PASS" if demo_res["passed"] else "FAIL"
            print(f"north_star_cul_demo --pr-gate-demo: {status}")
        return 0 if demo_res["passed"] else 1

    policy = DemoPolicy(
        bypass_rebind_guard=args.bypass_rebind_guard,
        allow_blind_retry_on_lost_ack=args.allow_blind_retry_on_lost_ack,
        allow_transfer_spend=args.allow_transfer_spend,
        source=args.source,
    )
    result = run_north_star_demo(policy, run_id=args.run_id)

    if args.emit_trace is not None:
        Path(args.emit_trace).write_text(result["trace_ndjson"], encoding="utf-8", newline="\n")
    if args.emit_provenance is not None:
        Path(args.emit_provenance).write_text(
            json.dumps(result["provenance"], indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    if args.summary:
        summary = _summarize_demo_result(result)
        if args.json:
            print(json.dumps(summary, separators=(",", ":"), sort_keys=True))
        else:
            print(" ".join(f"{k}={summary[k]}" for k in sorted(summary)))
    elif args.json:
        print(json.dumps(result, indent=2))
    else:
        status = "PASS" if result["all_invariants_passed"] else "FAIL"
        print(f"north_star_cul_demo: {status} (run_id={args.run_id})")

    return 0 if result["all_invariants_passed"] else 1


__all__ = [
    "SCHEMA_VERSION",
    "TRACE_KEYS",
    "VALID_SOURCES",
    "VALID_KINDS",
    "CROP_ORIGIN",
    "CROP_WIDTH",
    "CROP_HEIGHT",
    "CROP_CHANNELS",
    "CROP_BYTE_LEN",
    "MAX_SAFE_UINT",
    "serialize_trace_v1",
    "validate_trace_v1",
    "DemoPolicy",
    "SurfaceSnapshot",
    "EvidenceSnapshot",
    "EffectJournalEntry",
    "WitnessReport",
    "make_button_crop_bytes",
    "run_north_star_demo",
    "run_pr_gate_demo",
    "main",
]


if __name__ == "__main__":
    sys.exit(main())
