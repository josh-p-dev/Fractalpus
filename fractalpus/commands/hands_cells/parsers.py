"""Argparse subparser builders for ``fractalpus hands`` and ``fractalpus ghost-hands``."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from typing import Any

from fractalpus.commands.hands_cells.subcommands import (
    MULTI_PLATFORMS,
    SINGLE_PLATFORMS,
    backends_add_common_args,
)
from fractalpus.strangler_cells.hands_and_capsule_helpers import (
    positive_int as _positive_int,
)

HANDS_TIER_CHOICES: list[str] = [
    "isolated_hdesk",
    "watchable_os_desktop",
    "watchable_vd",
    "foreground_copilot",
]
HANDS_MODE_CHOICES: list[str] = [
    "persistent_profile",
    "attach_user",
    "auto_dual",
    "persistent",
    "persistent_swarm",
    "swarm",
    "attach",
    "auto",
]


def _add_gh_common_args(
    target: argparse.ArgumentParser,
    *,
    suppress_defaults: bool,
    include_path_alias: bool = False,
) -> None:
    dflt = argparse.SUPPRESS if suppress_defaults else None
    target.add_argument(
        "--repo-root",
        dest="gh_repo_root",
        default=dflt,
        help="Repository root for resolving config and relative paths.",
    )
    target.add_argument("--config", dest="gh_config", default=dflt, help="Explicit config JSON path.")
    target.add_argument("--json", dest="gh_json", action="store_true", default=dflt, help="Output JSON.")
    if include_path_alias:
        target.add_argument(
            "--kill-switch-path",
            "--path",
            dest="ghost_hands_kill_switch_path",
            default=dflt,
            help="Override kill-switch sentinel path.",
        )
    else:
        target.add_argument(
            "--kill-switch-path",
            dest="ghost_hands_kill_switch_path",
            default=dflt,
            help="Override kill-switch sentinel path.",
        )
    target.add_argument(
        "--outcomes-log",
        dest="gh_outcomes_log",
        default=dflt,
        help="Override Ghost Hands outcomes JSONL log path.",
    )
    target.add_argument(
        "--gh_daemon-addr",
        dest="gh_gh_daemon_addr",
        default=dflt,
        help="Optional ghost-handsd daemon loopback address (host:port) for keep-alive probing (env: FRACTALPUS_GHOST_HANDS_DAEMON_ADDR).",
    )


def register_extended_hands_parser(
    sub: argparse._SubParsersAction[Any],
    *,
    handlers: Mapping[str, Any],
    command_name: str = "hands",
) -> argparse.ArgumentParser:
    p_gh = sub.add_parser(
        command_name,
        help="Desktop/window Ghost Hands operator, capture, probe, topology, replay, auth, and kill-switch.",
    )
    _add_gh_common_args(p_gh, suppress_defaults=False)
    gh_sub = p_gh.add_subparsers(dest="gh_command", required=True)

    p_gh_status = gh_sub.add_parser(
        "status",
        help="Query ghost-hands-cli backend and kill-switch status.",
        description="Query ghost-hands-cli backend and kill-switch status (read-only inspection).",
        epilog=(
            "Exit codes:\n"
            "  0  Healthy / ready (read-only inspection).\n"
            "  1  Backend reported unhealthy state (ok: false, kill_switch_engaged: true,\n"
            "     available: false, ready: false, healthy: false, enabled: false, or non-zero native exit).\n"
            "  2  ghost-hands-cli binary not found, exec error/timeout, or policy gate abstention."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_gh_common_args(p_gh_status, suppress_defaults=True)
    p_gh_status.set_defaults(func=handlers["cmd_gh_status"])

    p_gh_topology = gh_sub.add_parser("topology", help="Inspect Ghost Hands window/display topology.")
    _add_gh_common_args(p_gh_topology, suppress_defaults=True)
    p_gh_topology.set_defaults(func=handlers["cmd_gh_topology"])

    p_gh_capture = gh_sub.add_parser("capture", help="Capture a target window via ghost-hands-cli (gated by kill-switch).")
    _add_gh_common_args(p_gh_capture, suppress_defaults=True)
    p_gh_capture.add_argument("--hwnd", default="owned-demo", help="Target window handle or alias (default: owned-demo).")
    p_gh_capture.set_defaults(func=handlers["cmd_gh_capture"])

    p_gh_probe = gh_sub.add_parser("probe", help="Probe text/UI state via ghost-hands-cli.")
    _add_gh_common_args(p_gh_probe, suppress_defaults=True)
    p_gh_probe.add_argument("--text", required=True, help="Probe text query.")
    p_gh_probe.add_argument("--hwnd", default=None, help="Optional target window handle or alias.")
    p_gh_probe.set_defaults(func=handlers["cmd_gh_probe"])

    p_gh_operator = gh_sub.add_parser("operator", help="Run Ghost Hands operator action via ghost-hands-cli (gated by kill-switch).")
    _add_gh_common_args(p_gh_operator, suppress_defaults=True)
    p_gh_operator.add_argument("--owned-window-demo", dest="owned_window_demo", action="store_true", help="Run the owned-window demo mode.")
    p_gh_operator.add_argument("--hwnd", default=None, help="Optional target window handle or alias.")
    p_gh_operator.add_argument("extra_args", nargs=argparse.REMAINDER, help="Additional arguments forwarded to ghost-hands-cli operator.")
    p_gh_operator.set_defaults(func=handlers["cmd_gh_operator"])

    p_gh_replay = gh_sub.add_parser("replay", help="Replay and summarize Ghost Hands outcomes JSONL telemetry.")
    _add_gh_common_args(p_gh_replay, suppress_defaults=True)
    p_gh_replay.add_argument("--limit", type=int, default=20, help="Number of trailing entries to return (<=0 for all; default: 20).")
    p_gh_replay.set_defaults(func=handlers["cmd_gh_replay"])

    p_gh_auth = gh_sub.add_parser("auth", help="Report effective Ghost Hands authorization policy.")
    _add_gh_common_args(p_gh_auth, suppress_defaults=True)
    p_gh_auth.set_defaults(func=handlers["cmd_gh_auth"])

    p_gh_ks = gh_sub.add_parser("kill-switch", help="Inspect, engage, or clear the Ghost Hands kill-switch sentinel.")
    _add_gh_common_args(p_gh_ks, suppress_defaults=True, include_path_alias=True)
    p_gh_ks.add_argument("action", choices=("status", "engage", "clear"), help="Kill-switch action.")
    p_gh_ks.set_defaults(func=handlers["cmd_ghost_hands_kill_switch"])

    p_gh_visual_qa = gh_sub.add_parser("visual-qa", help="Run Ghost Hands visual QA against an HTML file or localhost URL.")
    _add_gh_common_args(p_gh_visual_qa, suppress_defaults=True)
    p_gh_visual_qa.add_argument("--target", required=True, help="HTML file path or localhost URL.")
    p_gh_visual_qa.add_argument("--out", default=None, help="Optional receipt JSON output path.")
    p_gh_visual_qa.add_argument("--db", default=None, help="Optional element store SQLite DB path.")
    p_gh_visual_qa.add_argument("--trace-out", dest="trace_out", default=None, help="Optional trace output path.")
    p_gh_visual_qa.add_argument("--gh-bin", dest="gh_bin", default=None, help="Optional ghost-hands-cli binary override.")
    p_gh_visual_qa.add_argument(
        "--vision-mode",
        dest="vision_mode",
        default="jev-pyramid",
        choices=["jev-pyramid", "dom-only"],
        help="Vision pipeline mode (default: jev-pyramid).",
    )
    p_gh_visual_qa.set_defaults(func=handlers["cmd_gh_visual_qa"])

    p_gh_find = gh_sub.add_parser("find", help="Locate a UI target inside an image using JevVisualPyramid.")
    _add_gh_common_args(p_gh_find, suppress_defaults=True)
    p_gh_find.add_argument("--image", required=True, help="Path to screenshot or UI image.")
    p_gh_find.add_argument("--query", required=True, help="Target UI element description or query.")
    p_gh_find.set_defaults(func=handlers["cmd_gh_find"])

    p_gh_index = gh_sub.add_parser("index", help="Index and BM25-query UI elements via the Ghost Hands element store.")
    _add_gh_common_args(p_gh_index, suppress_defaults=True)
    p_gh_index.add_argument("--source", required=True, help="Source HTML path or localhost URL.")
    p_gh_index.add_argument("--query", required=True, help="BM25 query string.")
    p_gh_index.add_argument("--db", default=None, help="Optional element store SQLite DB path.")
    p_gh_index.add_argument("--limit", type=int, default=10, help="Maximum number of results (default: 10).")
    p_gh_index.set_defaults(func=handlers["cmd_gh_index"])

    p_gh_pool = gh_sub.add_parser("pool", help="Run a batch of Ghost Hands tasks across a worker pool.")
    _add_gh_common_args(p_gh_pool, suppress_defaults=True)
    p_gh_pool.add_argument("--workers", type=int, required=True, help="Number of pool workers.")
    p_gh_pool.add_argument("--tasks", required=True, help="JSON array string or path to a JSON file of task objects.")
    p_gh_pool.add_argument("--db", default=None, help="Optional element store SQLite DB path.")
    p_gh_pool.set_defaults(func=handlers["cmd_gh_pool"])

    p_gh_dispatch = gh_sub.add_parser(
        "dispatch",
        help="Dispatch a UI action via hybrid A11y -> CDP -> UIA -> Jev dirty-tile fallback.",
    )
    _add_gh_common_args(p_gh_dispatch, suppress_defaults=True)
    p_gh_dispatch.add_argument("--tab", required=True, help="Target tab identifier.")
    p_gh_dispatch.add_argument("--target", required=True, help="Target selector (e.g. role:name).")
    p_gh_dispatch.add_argument("--origin", default="http://127.0.0.1", help="Allowed origin URL.")
    p_gh_dispatch.add_argument("--db", default=None, help="Optional element store SQLite DB path.")
    p_gh_dispatch.add_argument("--fixture", default=None, help="Optional offline JSON fixture path.")
    p_gh_dispatch.add_argument(
        "--cdp-url",
        default=None,
        help="Live Chrome/CDP debugging HTTP endpoint URL (env: FRACTALPUS_CDP_URL, default: http://127.0.0.1:9222).",
    )
    p_gh_dispatch.add_argument("--force-vision", action="store_true", help="Force Jev dirty-tile vision fallback.")
    p_gh_dispatch.add_argument("--occluded", action="store_true", help="Signal that the target is occluded.")
    p_gh_dispatch.add_argument("--canvas", action="store_true", help="Signal that the target is inside a canvas.")
    p_gh_dispatch.add_argument("--unlabelled", action="store_true", help="Signal that the target is unlabelled.")
    p_gh_dispatch.set_defaults(func=handlers["cmd_gh_dispatch"])

    p_gh_hunt = gh_sub.add_parser(
        "hunt",
        help="Closed-loop visual bug-hunt with anti-cheat golden-baseline firewall (S5).",
    )
    _add_gh_common_args(p_gh_hunt, suppress_defaults=True)
    p_gh_hunt.add_argument("--url", default="", help="Loopback target URL (e.g. http://127.0.0.1:8080).")
    p_gh_hunt.add_argument("--out", required=True, help="Output directory for defects JSON, PNGs, and receipts.")
    p_gh_hunt.add_argument("--verify-locked", dest="verify_locked", action="store_true", help="Lock golden baselines/tests via eval_firewall SHA-256 manifest.")
    p_gh_hunt.add_argument("--golden", action="append", default=[], help="Path (file or directory) to pin and lock as golden baseline/test.")
    p_gh_hunt.add_argument("--fixture", default=None, help="Optional offline HTML fixture path.")
    p_gh_hunt.add_argument("--test-mutation", dest="test_mutation", action="append", default=[], help="Optional candidate mutation path to verify firewall blocking.")
    p_gh_hunt.set_defaults(func=handlers["cmd_gh_hunt"])

    p_gh_counterfactual = gh_sub.add_parser("counterfactual", help="Run the 10-variant CDP counterfactual UI verification harness.")
    p_gh_counterfactual.add_argument("--rubric-path", dest="rubric_path", default=None, help="Optional external JSON rubric path for blind scoring.")
    p_gh_counterfactual.add_argument("--output", dest="output", default=None, help="Optional path to write the JSON receipt.")
    p_gh_counterfactual.add_argument("--mode", choices=("sequential", "parallel", "both"), default="both", help="Execution mode (default: both).")
    p_gh_counterfactual.add_argument("--headless", dest="headless", action="store_true", default=True, help="Run Chromium headless (default: True).")
    p_gh_counterfactual.add_argument("--no-headless", dest="headless", action="store_false", help="Run Chromium off-screen instead of headless.")
    p_gh_counterfactual.set_defaults(func=handlers["cmd_gh_counterfactual"])

    p_gh_ab_diff = gh_sub.add_parser("ab-diff", help="Run a parallel 2-tab CDP A/B visual and behavioral diff.")
    p_gh_ab_diff.add_argument("--baseline-url", dest="baseline_url", required=True, help="Baseline URL for tab A.")
    p_gh_ab_diff.add_argument("--candidate-url", dest="candidate_url", required=True, help="Candidate URL for tab B.")
    p_gh_ab_diff.add_argument("--assertions-path", "--rubric-path", dest="assertions_path", default=None, help="Optional blind CoS assertions JSON path (alias: --rubric-path).")
    p_gh_ab_diff.add_argument("--journey-path", dest="journey_path", default=None, help="Optional semantic journey JSON path.")
    p_gh_ab_diff.add_argument("--output", dest="output", default=None, help="Optional path to write the JSON receipt.")
    p_gh_ab_diff.add_argument("--headless", dest="headless", action="store_true", default=True, help="Run Chromium headless (default: True).")
    p_gh_ab_diff.add_argument("--no-headless", dest="headless", action="store_false", help="Run Chromium off-screen instead of headless.")
    p_gh_ab_diff.add_argument("--json", action="store_true", default=False, help="Emit receipt JSON to stdout.")
    p_gh_ab_diff.set_defaults(func=handlers["cmd_gh_ab_diff"])

    p_gh_vtrace = gh_sub.add_parser("validate-trace", help="Validate a Ghost Hands v1 trace JSONL file.")
    p_gh_vtrace.add_argument("trace_path", help="Path to trace JSONL file.")
    p_gh_vtrace.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_vtrace.set_defaults(func=handlers["cmd_gh_validate_trace"])

    p_gh_scout = gh_sub.add_parser("scout", add_help=False, help="Forward commands to scripts/ghost_hands_research_scout.py.")
    p_gh_scout.add_argument("gh_extra_args", nargs=argparse.REMAINDER)
    p_gh_scout.set_defaults(func=handlers["cmd_gh_scout"])

    p_gh_defect = gh_sub.add_parser("defect", help="Inspect Ghost Hands defect ticket schema via fractalpus.ghost_hands.defect_ticket.")
    p_gh_defect.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_defect.set_defaults(func=handlers["cmd_gh_defect"])

    p_gh_vgate = gh_sub.add_parser("visual-gate", help="Inspect Ghost Hands visual PR gate via fractalpus.ghost_hands.visual_pr_gate.")
    p_gh_vgate.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_vgate.set_defaults(func=handlers["cmd_gh_visual_gate"])

    p_gh_cdp = gh_sub.add_parser("cdp", help="Inspect Ghost Hands CDP channel via fractalpus.ghost_hands.cdp_channel.")
    p_gh_cdp.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_cdp.set_defaults(func=handlers["cmd_gh_cdp"])

    p_gh_modality = gh_sub.add_parser("modality", help="Inspect modality router via fractalpus.modality_router.")
    p_gh_modality.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_modality.set_defaults(func=handlers["cmd_gh_modality"])

    p_gh_review_ux = gh_sub.add_parser("review-ux", help="Run UX/visual PR diff review via fractalpus.ghost_hands.visual_pr_gate and defect_ticket.")
    p_gh_review_ux.add_argument("--before", default=None, help="Optional baseline image path.")
    p_gh_review_ux.add_argument("--after", default=None, help="Optional candidate image path.")
    p_gh_review_ux.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_review_ux.set_defaults(func=handlers["cmd_gh_review_ux"])

    p_gh_check_frames = gh_sub.add_parser("check-frames", help="Check whether two PNG frames can short-circuit via dHash.")
    p_gh_check_frames.add_argument("--prev", default=None, help="Optional previous PNG frame path.")
    p_gh_check_frames.add_argument("--curr", default=None, help="Optional current PNG frame path.")
    p_gh_check_frames.add_argument("--threshold", type=int, default=4, help="Maximum dHash Hamming distance for short-circuit (default: 4).")
    p_gh_check_frames.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_check_frames.set_defaults(func=handlers["cmd_gh_check_frames"])

    p_gh_compare = gh_sub.add_parser("compare", help="Compare two PNG frames with 64-bit dHash and Hamming distance.")
    p_gh_compare.add_argument("--frame-a", dest="frame_a", default=None, help="Optional first PNG frame path.")
    p_gh_compare.add_argument("--frame-b", dest="frame_b", default=None, help="Optional second PNG frame path.")
    p_gh_compare.add_argument("--threshold", type=int, default=4, help="Maximum dHash Hamming distance for near-match (default: 4).")
    p_gh_compare.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_compare.set_defaults(func=handlers["cmd_gh_compare"])

    p_gh_digest = gh_sub.add_parser("digest", help="Digest and validate Ghost Hands v1 trace NDJSON or defect ticket schema.")
    p_gh_digest.add_argument("--trace", default=None, help="Optional path to a Ghost Hands v1 trace NDJSON file.")
    p_gh_digest.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh_digest.set_defaults(func=handlers["cmd_gh_digest"])

    return p_gh


def register_hands_subparser(
    subparsers: argparse._SubParsersAction[Any],
    *,
    handlers: Mapping[str, Any],
    command_name: str = "hands",
) -> None:
    p_hands = subparsers.add_parser(
        command_name,
        help=(
            "Universal Ghost Hands actuation: ANY native OS desktop app/GUI "
            "(mouse+keyboard across Isolated HDESKs, Virtual Desktops 2..N, Co-Pilot) "
            "+ parallel real browsers."
        ),
    )
    hands_sub = p_hands.add_subparsers(dest="hands_command", required=True)
    cmd_hands_fn = handlers["cmd_hands"]

    p_hands_status = hands_sub.add_parser("status", help="Probe universal desktop and browser Ghost Hands readiness.")
    p_hands_status.add_argument("--repo", default=".")
    p_hands_status.add_argument("--port", type=int, default=9222)
    p_hands_status.add_argument("--host", default="127.0.0.1")
    p_hands_status.add_argument("--no-cache", action="store_true")
    p_hands_status.add_argument("--no-cdp-probe", action="store_true")
    p_hands_status.add_argument("--json", action="store_true")
    p_hands_status.set_defaults(func=cmd_hands_fn)

    p_hands_desktop = hands_sub.add_parser("desktop", help="Actuate any native OS desktop application.")
    p_hands_desktop.add_argument("--app", required=True)
    p_hands_desktop.add_argument("--action", action="append", default=[])
    p_hands_desktop.add_argument("--tier", choices=HANDS_TIER_CHOICES, default="isolated_hdesk")
    p_hands_desktop.add_argument("--arm-foreground", action="store_true", help="Arm a short-TTL foreground_copilot session (auto-disarms on TTL expiry or focus loss).")
    p_hands_desktop.add_argument("--arm-foreground-ttl", type=float, default=None, help="TTL in seconds for --arm-foreground (default: 30).")
    p_hands_desktop.add_argument("--copilot-armed", action="store_true")
    p_hands_desktop.add_argument("--dry-run", action="store_true")
    p_hands_desktop.add_argument("--repo", default=".")
    p_hands_desktop.add_argument("--json", action="store_true")
    p_hands_desktop.set_defaults(func=cmd_hands_fn)

    p_hands_act = hands_sub.add_parser("act", help="Dispatch a universal Ghost Hands goal across desktop or browser.")
    p_hands_act.add_argument("--goal", required=True)
    p_hands_act.add_argument("--surface", choices=["auto", "desktop", "browser"], default="auto")
    p_hands_act.add_argument("--app", default="")
    p_hands_act.add_argument("--urls", nargs="+", default=None)
    p_hands_act.add_argument("--tier", choices=HANDS_TIER_CHOICES, default="isolated_hdesk")
    p_hands_act.add_argument("--mode", choices=HANDS_MODE_CHOICES, default="persistent_profile")
    p_hands_act.add_argument("--max-tabs", type=_positive_int, default=None)
    p_hands_act.add_argument("--arm-foreground", action="store_true", help="Arm a short-TTL foreground_copilot session (auto-disarms on TTL expiry or focus loss).")
    p_hands_act.add_argument("--arm-foreground-ttl", type=float, default=None, help="TTL in seconds for --arm-foreground (default: 30).")
    p_hands_act.add_argument("--copilot-armed", action="store_true")
    p_hands_act.add_argument("--dry-run", action="store_true")
    p_hands_act.add_argument("--repo", default=".")
    p_hands_act.add_argument("--json", action="store_true")
    p_hands_act.set_defaults(func=cmd_hands_fn)

    p_hands_windows = hands_sub.add_parser("windows", help="Discover native desktop windows.")
    p_hands_windows.add_argument("--tier", choices=HANDS_TIER_CHOICES, default="isolated_hdesk")
    p_hands_windows.add_argument("--query", default="")
    p_hands_windows.add_argument("--repo", default=".")
    p_hands_windows.add_argument("--json", action="store_true")
    p_hands_windows.set_defaults(func=cmd_hands_fn)

    p_hands_capture = hands_sub.add_parser("capture", help="Capture a native desktop surface.")
    p_hands_capture.add_argument("--app", default="")
    p_hands_capture.add_argument("--hwnd", default="")
    p_hands_capture.add_argument("--tier", choices=HANDS_TIER_CHOICES, default="isolated_hdesk")
    p_hands_capture.add_argument("--out", default="")
    p_hands_capture.add_argument("--repo", default=".")
    p_hands_capture.add_argument("--json", action="store_true")
    p_hands_capture.set_defaults(func=cmd_hands_fn)

    p_hands_browse = hands_sub.add_parser("browse", help="Dispatch parallel real browser navigation.")
    p_hands_browse.add_argument("--urls", nargs="+", default=None)
    p_hands_browse.add_argument("--query", default="")
    p_hands_browse.add_argument("--max-tabs", type=_positive_int, default=None)
    p_hands_browse.add_argument("--mode", choices=HANDS_MODE_CHOICES, default="persistent_profile")
    p_hands_browse.add_argument("--dry-run", action="store_true")
    p_hands_browse.add_argument("--repo", default=".")
    p_hands_browse.add_argument("--json", action="store_true")
    p_hands_browse.set_defaults(func=cmd_hands_fn)

    p_hands_attach = hands_sub.add_parser("attach", help="Discover or show launch shortcut for live CDP browser attach.")
    p_hands_attach.add_argument("--port", type=int, default=9222)
    p_hands_attach.add_argument("--host", default="127.0.0.1")
    p_hands_attach.add_argument("--repo", default=".")
    p_hands_attach.add_argument("--json", action="store_true")
    p_hands_attach.set_defaults(func=cmd_hands_fn)

    p_hands_policy = hands_sub.add_parser("policy", help="Evaluate Ghost Hands Tier A/B and kill-switch policy.")
    p_hands_policy.add_argument("--action", required=True)
    p_hands_policy.add_argument("--target", default="")
    p_hands_policy.add_argument("--surface", choices=["universal", "desktop", "browser"], default="universal")
    p_hands_policy.add_argument("--tier", choices=HANDS_TIER_CHOICES, default="isolated_hdesk")
    p_hands_policy.add_argument("--arm-foreground", action="store_true", help="Arm a short-TTL foreground_copilot session (auto-disarms on TTL expiry or focus loss).")
    p_hands_policy.add_argument("--arm-foreground-ttl", type=float, default=None, help="TTL in seconds for --arm-foreground (default: 30).")
    p_hands_policy.add_argument("--copilot-armed", action="store_true")
    p_hands_policy.add_argument("--repo", default=".")
    p_hands_policy.add_argument("--json", action="store_true")
    p_hands_policy.set_defaults(func=cmd_hands_fn)

    p_hands_chaos = hands_sub.add_parser(
        "chaos-probes",
        help="Run Ghost Hands dogfood chaos probes (preemption, UIA timeout, opaque black, optional daemon crash recovery).",
    )
    p_hands_chaos.add_argument("--hwnd", type=int, default=None)
    p_hands_chaos.add_argument("--timeout-ms", type=int, default=1500)
    p_hands_chaos.add_argument("--simulate-timeout", action="store_true")
    p_hands_chaos.add_argument("--daemon-exe", default=None)
    p_hands_chaos.add_argument("--kill-switch-path", default=None)
    p_hands_chaos.add_argument("--repo", default=".")
    p_hands_chaos.add_argument("--json", action="store_true")
    p_hands_chaos.set_defaults(func=cmd_hands_fn)

    p_hands_facade = hands_sub.add_parser("facade", help="Query the high-level GhostHands facade status.")
    p_hands_facade.add_argument("--repo", default=".")
    p_hands_facade.add_argument("--no-cdp-probe", action="store_true")
    p_hands_facade.add_argument("--json", action="store_true")
    p_hands_facade.set_defaults(func=cmd_hands_fn)

    p_hands_backends = hands_sub.add_parser("backends", help="Probe cross-platform Ghost Hands core availability (Windows/Linux/macOS).")
    p_hands_backends.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON output.")
    p_hands_backends.set_defaults(func=handlers["cmd_hands_backends"], backends_subcommand="probe", platform="auto")
    b_nested = p_hands_backends.add_subparsers(dest="backends_subcommand", required=False)
    b_probe = b_nested.add_parser("probe", help="Probe native Ghost Hands backend capabilities for a platform.")
    backends_add_common_args(b_probe, SINGLE_PLATFORMS, "Target platform to probe (default: auto).")
    b_probe.set_defaults(func=handlers["cmd_hands_backends"], backends_subcommand="probe")
    b_cap = b_nested.add_parser("capabilities", help="Show capability report(s) for one or all platforms.")
    backends_add_common_args(b_cap, MULTI_PLATFORMS, "Target platform or 'all' (default: auto).")
    b_cap.set_defaults(func=handlers["cmd_hands_backends"], backends_subcommand="capabilities")
    b_test = b_nested.add_parser("self-test", help="Run non-destructive self-test checks for one or all platforms.")
    backends_add_common_args(b_test, MULTI_PLATFORMS, "Target platform or 'all' (default: auto).")
    b_test.set_defaults(func=handlers["cmd_hands_backends"], backends_subcommand="self-test")

    p_hands_seats = hands_sub.add_parser("seats", help="Inspect live desktop seat-pool allocation, backpressure, fairness, and lease state.")
    p_hands_seats.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON output.")
    p_hands_seats.add_argument("--status", action="store_true", default=False, help="Include live pool snapshot status.")
    p_hands_seats.add_argument("--schedule", action="store_true", default=False, help="Run read-only seat admission scheduling check.")
    p_hands_seats.set_defaults(func=handlers["cmd_hands_seats"])

    p_hands_spine = hands_sub.add_parser("spine", help="Inspect unified multi-seat spine health and latency telemetry.")
    p_hands_spine.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON output.")
    p_hands_spine.add_argument("--status", action="store_true", default=False, help="Include multi-seat spine snapshot status.")
    p_hands_spine.add_argument("--latency", action="store_true", default=False, help="Include spine latency telemetry summary.")
    p_hands_spine.set_defaults(func=handlers["cmd_hands_spine"])

    _tmp_root = argparse.ArgumentParser(add_help=False)
    _tmp_sub = _tmp_root.add_subparsers(dest="_tmp_cmd")
    _tmp_gh = register_extended_hands_parser(_tmp_sub, handlers=handlers, command_name=command_name)
    _ext_action = next(
        (act for act in _tmp_gh._actions if isinstance(act, argparse._SubParsersAction)),
        None,
    )
    if _ext_action is not None:
        _help_by_name = {ca.dest: ca for ca in _ext_action._choices_actions}
        for _ext_name, _ext_parser in _ext_action.choices.items():
            if _ext_name in hands_sub.choices:
                continue
            hands_sub.choices[_ext_name] = _ext_parser
            hands_sub._name_parser_map[_ext_name] = _ext_parser
            _ca = _help_by_name.get(_ext_name)
            if _ca is not None:
                hands_sub._choices_actions.append(_ca)
