"""Deterministic, zero-network virtual-desktop/profile slot planner for browser farms.

Allocates isolated virtual-desktop and profile-directory slots for concurrent
browser research/diff tasks with capacity caps and deterministic cleanup receipts.
Uses Python standard library only.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sys
from typing import Any, Sequence

VALID_KINDS = frozenset({"research", "diff"})
VALID_STATES = frozenset({"allocated", "released"})
_NON_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


@dataclass(frozen=True)
class BrowserSlot:
    slot_id: str
    task_id: str
    desktop_id: str
    profile_dir: str
    kind: str
    state: str = "allocated"


@dataclass(frozen=True)
class CleanupReceipt:
    run_id: str
    desktop_ids: list[str]
    profile_dirs: list[str]
    released_slot_ids: list[str]
    command_hint: str
    verified: bool = False


@dataclass(frozen=True)
class SlotPlan:
    run_id: str
    max_slots: int
    max_per_desktop: int
    allocated: list[BrowserSlot]
    rejected: list[str]
    cleanup_receipt: CleanupReceipt


def _sanitize_slug(value: str, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    raw = value.strip()
    if not raw:
        raise ValueError(f"{field_name} must not be empty")
    cleaned = raw.replace("\\", "-").replace("/", "-").replace("..", "-")
    cleaned = _NON_SLUG_RE.sub("-", cleaned).strip("._-")
    if not cleaned:
        raise ValueError(f"{field_name} produced an empty slug after sanitization: {value!r}")
    return cleaned.lower()


def _safe_profile_dir(base_profile_dir: str, run_slug: str, slot_folder: str) -> str:
    base = Path(base_profile_dir).resolve()
    candidate = (base / run_slug / slot_folder).resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"profile_dir escapes base_profile_dir: {candidate}") from exc
    return candidate.as_posix()


def build_cleanup_receipt(plan: SlotPlan) -> CleanupReceipt:
    """Build a deterministic cleanup manifest for a SlotPlan."""
    desktop_ids = sorted({slot.desktop_id for slot in plan.allocated})
    profile_dirs = [slot.profile_dir for slot in plan.allocated]
    released_slot_ids = [
        slot.slot_id for slot in plan.allocated if slot.state == "released"
    ]
    return CleanupReceipt(
        run_id=plan.run_id,
        desktop_ids=desktop_ids,
        profile_dirs=profile_dirs,
        released_slot_ids=released_slot_ids,
        command_hint=f"python benchmarks/browser_farm_plan.py cleanup --plan-file {plan.run_id}.plan.json --json",
        verified=False,
    )


def plan_slots(
    task_ids: Sequence[str],
    *,
    run_id: str = "default",
    max_slots: int = 4,
    max_per_desktop: int = 2,
    base_profile_dir: str = ".browser-farm/profiles",
    kind: str = "research",
) -> SlotPlan:
    """Deterministically allocate virtual-desktop/profile slots for tasks."""
    if max_slots < 1:
        raise ValueError("max_slots must be >= 1")
    if max_per_desktop < 1:
        raise ValueError("max_per_desktop must be >= 1")
    if kind not in VALID_KINDS:
        raise ValueError(f"kind must be one of {sorted(VALID_KINDS)}, got {kind!r}")
    run_slug = _sanitize_slug(run_id, field_name="run_id")

    seen: set[str] = set()
    normalized_tasks: list[str] = []
    for task_id in task_ids:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_ids must not contain empty or whitespace-only entries")
        stripped = task_id.strip()
        if stripped in seen:
            raise ValueError(f"duplicate task_id: {stripped!r}")
        seen.add(stripped)
        normalized_tasks.append(stripped)

    allocated: list[BrowserSlot] = []
    rejected: list[str] = []
    for idx, task_id in enumerate(normalized_tasks):
        if idx >= max_slots:
            rejected.append(task_id)
            continue
        desktop_index = idx // max_per_desktop
        slot_id = f"{run_slug}-slot-{idx:02d}"
        task_slug = _sanitize_slug(task_id, field_name="task_id")
        profile_dir = _safe_profile_dir(base_profile_dir, run_slug, f"{slot_id}-{task_slug}")
        allocated.append(
            BrowserSlot(
                slot_id=slot_id,
                task_id=task_id,
                desktop_id=f"desktop-{desktop_index}",
                profile_dir=profile_dir,
                kind=kind,
                state="allocated",
            )
        )

    placeholder = CleanupReceipt(
        run_id=run_id.strip(),
        desktop_ids=[],
        profile_dirs=[],
        released_slot_ids=[],
        command_hint="",
        verified=False,
    )
    plan = SlotPlan(
        run_id=run_id.strip(),
        max_slots=max_slots,
        max_per_desktop=max_per_desktop,
        allocated=allocated,
        rejected=rejected,
        cleanup_receipt=placeholder,
    )
    return SlotPlan(
        run_id=plan.run_id,
        max_slots=plan.max_slots,
        max_per_desktop=plan.max_per_desktop,
        allocated=plan.allocated,
        rejected=plan.rejected,
        cleanup_receipt=build_cleanup_receipt(plan),
    )


def release_slot(plan: SlotPlan, slot_id: str) -> SlotPlan:
    """Return a new SlotPlan with the given slot marked released."""
    found = False
    updated_slots: list[BrowserSlot] = []
    for slot in plan.allocated:
        if slot.slot_id == slot_id:
            found = True
            updated_slots.append(
                BrowserSlot(
                    slot_id=slot.slot_id,
                    task_id=slot.task_id,
                    desktop_id=slot.desktop_id,
                    profile_dir=slot.profile_dir,
                    kind=slot.kind,
                    state="released",
                )
            )
        else:
            updated_slots.append(slot)
    if not found:
        raise ValueError(f"unknown slot_id: {slot_id!r}")

    updated = SlotPlan(
        run_id=plan.run_id,
        max_slots=plan.max_slots,
        max_per_desktop=plan.max_per_desktop,
        allocated=updated_slots,
        rejected=list(plan.rejected),
        cleanup_receipt=plan.cleanup_receipt,
    )
    return SlotPlan(
        run_id=updated.run_id,
        max_slots=updated.max_slots,
        max_per_desktop=updated.max_per_desktop,
        allocated=updated.allocated,
        rejected=updated.rejected,
        cleanup_receipt=build_cleanup_receipt(updated),
    )


def plan_to_dict(plan: SlotPlan) -> dict[str, Any]:
    return asdict(plan)


def receipt_to_dict(receipt: CleanupReceipt) -> dict[str, Any]:
    return asdict(receipt)


def plan_from_dict(data: dict[str, Any]) -> SlotPlan:
    slots = [BrowserSlot(**slot) for slot in data["allocated"]]
    receipt = CleanupReceipt(**data["cleanup_receipt"])
    return SlotPlan(
        run_id=data["run_id"],
        max_slots=int(data["max_slots"]),
        max_per_desktop=int(data["max_per_desktop"]),
        allocated=slots,
        rejected=list(data["rejected"]),
        cleanup_receipt=receipt,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="browser_farm_plan",
        description="Deterministic virtual-desktop/profile slot planner for browser farms.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    plan_cmd = sub.add_parser("plan", help="Allocate browser slots for tasks.")
    plan_cmd.add_argument("--tasks", nargs="+", required=True, help="Task IDs to allocate.")
    plan_cmd.add_argument("--run-id", default="default", help="Run identifier.")
    plan_cmd.add_argument("--max-slots", type=int, default=4, help="Global max slots.")
    plan_cmd.add_argument(
        "--max-per-desktop", type=int, default=2, help="Max slots per virtual desktop."
    )
    plan_cmd.add_argument(
        "--base-profile-dir",
        default=".browser-farm/profiles",
        help="Base directory for isolated browser profiles.",
    )
    plan_cmd.add_argument(
        "--kind", choices=sorted(VALID_KINDS), default="research", help="Slot kind."
    )
    plan_cmd.add_argument("--json", action="store_true", help="Emit JSON output.")

    cleanup_cmd = sub.add_parser("cleanup", help="Emit cleanup receipt for a saved plan JSON.")
    cleanup_cmd.add_argument("--plan-file", required=True, help="Path to saved plan JSON file.")
    cleanup_cmd.add_argument("--json", action="store_true", help="Emit JSON output.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "plan":
        plan = plan_slots(
            args.tasks,
            run_id=args.run_id,
            max_slots=args.max_slots,
            max_per_desktop=args.max_per_desktop,
            base_profile_dir=args.base_profile_dir,
            kind=args.kind,
        )
        if args.json:
            print(json.dumps(plan_to_dict(plan), indent=2, sort_keys=True))
        else:
            print(
                f"run_id={plan.run_id} allocated={len(plan.allocated)} "
                f"rejected={len(plan.rejected)} desktops={len(plan.cleanup_receipt.desktop_ids)}"
            )
            for slot in plan.allocated:
                print(f"  {slot.slot_id} -> {slot.desktop_id} task={slot.task_id} dir={slot.profile_dir}")
            if plan.rejected:
                print(f"  rejected: {', '.join(plan.rejected)}")
        return 0

    if args.command == "cleanup":
        raw = Path(args.plan_file).read_text(encoding="utf-8")
        plan = plan_from_dict(json.loads(raw))
        receipt = build_cleanup_receipt(plan)
        if args.json:
            print(json.dumps(receipt_to_dict(receipt), indent=2, sort_keys=True))
        else:
            print(
                f"run_id={receipt.run_id} desktops={','.join(receipt.desktop_ids)} "
                f"profiles={len(receipt.profile_dirs)} released={len(receipt.released_slot_ids)} "
                f"verified={receipt.verified}"
            )
        return 0

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
