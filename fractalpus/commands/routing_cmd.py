"""Self-registering CLI command cell for live routing and ACTIVE BAI status."""

from __future__ import annotations

import json
from typing import Any

from fractalpus.commands import CommandSpec


def _fmt_float(value: Any, precision: int = 4) -> str:
    if value is None or isinstance(value, bool):
        return "-"
    try:
        return f"{float(value):.{precision}f}"
    except (TypeError, ValueError):
        return "-"


def _arm_flags(arm: dict[str, Any], race: dict[str, Any]) -> str:
    flags: list[str] = []
    arm_id = str(arm.get("arm_id", ""))
    if arm.get("winner") or (race.get("winner") and str(race.get("winner")) == arm_id):
        flags.append("winner")
    if arm.get("promoted") or str(race.get("promoted_arm") or "") == arm_id:
        flags.append("promoted")
    if arm.get("eliminated") or arm_id in (race.get("eliminated_arms") or ()):
        flags.append("eliminated")
    if arm.get("regression_alert") or arm.get("regression") or arm_id in (race.get("regression_alerts") or ()):
        flags.append("regression")
    return ",".join(flags) if flags else "-"


def _render_bai_status_text(snapshot: dict[str, Any]) -> str:
    lines: list[str] = []
    mode = snapshot.get("mode", "ACTIVE")
    ledger_path = snapshot.get("ledger_path", "")
    lines.append(f"Mode: {mode}")
    lines.append(f"Ledger: {ledger_path}")

    summary = snapshot.get("ledger") if isinstance(snapshot.get("ledger"), dict) else snapshot
    contracts = summary.get("contracts_count", 0)
    effects = summary.get("effects_count", 0)
    joined = summary.get("joined_count", 0)
    pending = summary.get("pending_contracts_count", 0)
    orphaned = summary.get("orphaned_effects_count", 0)
    corrupt = summary.get("corrupt_lines_count", summary.get("corrupt_lines", 0))
    lines.append(
        f"Counts: contracts={contracts} effects={effects} joined={joined} "
        f"pending={pending} orphaned={orphaned} corrupt={corrupt}"
    )

    raw_races = snapshot.get("races", {})
    if isinstance(raw_races, dict):
        race_items = [(str(k), v if isinstance(v, dict) else {}) for k, v in sorted(raw_races.items())]
    elif isinstance(raw_races, list):
        race_items = [
            (str(r.get("race_key", f"race-{idx}")), r)
            for idx, r in enumerate(raw_races)
            if isinstance(r, dict)
        ]
    else:
        race_items = []

    if not race_items:
        lines.append("Races: (none)")
        return "\n".join(lines)

    for race_key, race in race_items:
        winner = race.get("winner") or "-"
        promoted = race.get("promoted_arm") or (
            race.get("promotion_eligible") if "promotion_eligible" in race else bool(race.get("promoted_arms"))
        )
        regression = bool(race.get("regression_alerts")) if "regression_alerts" in race else bool(race.get("regression", False))
        lines.append("")
        lines.append(
            f"Race: {race_key} (winner={winner}, promoted={promoted}, regression={regression})"
        )
        lines.append(f"  {'ARM':<28} {'STATUS':<12} {'N':>4} {'MEAN':>9} {'CI_LOW':>9} {'CI_HIGH':>9}  FLAGS")
        raw_arms = race.get("arms", [])
        if isinstance(raw_arms, dict):
            arm_list = [
                {"arm_id": str(aid), **(info if isinstance(info, dict) else {})}
                for aid, info in sorted(raw_arms.items())
            ]
        elif isinstance(raw_arms, list):
            arm_list = [a for a in raw_arms if isinstance(a, dict)]
        else:
            arm_list = []

        for arm in arm_list:
            arm_id = str(arm.get("arm_id", ""))
            status = str(arm.get("status", "active"))
            n = arm.get("n", 0)
            mean = _fmt_float(arm.get("mean"))
            ci_low = _fmt_float(arm.get("ci_lower", arm.get("ci_low", arm.get("lower"))))
            ci_high = _fmt_float(arm.get("ci_upper", arm.get("ci_high", arm.get("upper"))))
            flags = _arm_flags(arm, race)
            lines.append(
                f"  {arm_id:<28} {status:<12} {n:>4} {mean:>9} {ci_low:>9} {ci_high:>9}  {flags}"
            )

    return "\n".join(lines)


def cmd_bai_status(args: Any) -> int:
    from fractalpus.routing.bandit_cells.thompson_bai import bai_status_snapshot

    kwargs: dict[str, Any] = {
        "ops_dir": getattr(args, "ops_dir", None),
        "ledger_path": getattr(args, "ledger", None),
        "race_key": getattr(args, "race", None),
    }
    min_samples = getattr(args, "min_samples", None)
    if min_samples is not None:
        kwargs["min_promotion_samples"] = int(min_samples)
    snapshot = bai_status_snapshot(**kwargs)
    if getattr(args, "json", False):
        print(json.dumps(snapshot, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(_render_bai_status_text(snapshot))
    return 0


def cmd_routing(args: Any) -> int:
    subcmd = getattr(args, "routing_subcommand", None)
    if subcmd == "bai-status":
        return cmd_bai_status(args)
    parser = getattr(args, "_routing_parser", None)
    if parser is not None:
        parser.print_help()
    return 0


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "routing",
        help="Inspect live routing and ACTIVE BAI specialist racing.",
    )
    parser.set_defaults(func=cmd_routing, _routing_parser=parser)
    nested = parser.add_subparsers(dest="routing_subcommand")

    p_bai = nested.add_parser(
        "bai-status",
        help="Show live ACTIVE BAI racing status from the decision ledger.",
    )
    p_bai.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_bai.add_argument("--ops-dir", default=None, help="Override .ops directory.")
    p_bai.add_argument("--ledger", default=None, help="Override decision ledger JSONL path.")
    p_bai.add_argument("--race", default=None, help="Filter to a single race_key.")
    p_bai.add_argument("--min-samples", type=int, default=None, help="Minimum samples override.")
    p_bai.set_defaults(func=cmd_bai_status)
    return parser


COMMAND_SPEC = CommandSpec(
    name="routing",
    help="Inspect live routing and ACTIVE BAI specialist racing.",
    register_parser=register_parser,
    handler=cmd_routing,
    group="routing",
)
