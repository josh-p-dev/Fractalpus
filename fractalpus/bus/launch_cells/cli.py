"""CLI argument registration for launch, launch-one, and launch-sniper."""
from __future__ import annotations

import argparse

from fractalpus.bus.launch_cells import launch_facade as _lf


def _cmd_launch(args):
    return _lf().cmd_launch(args)


def _cmd_launch_one(args):
    return _lf().cmd_launch_one(args)


def register_launch_commands(subparsers, org_bus_mod=None):
    org_bus = _lf().resolve_org_bus(org_bus_mod)
    COMPOSABLE_ROLES = org_bus.COMPOSABLE_ROLES

    p_launch = subparsers.add_parser(
        "launch",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Minimal manifest JSON schema:\n"
            "  {\n"
            "    \"conversations\": [\n"
            "      {\n"
            "        \"slot\": \"lane_1\",\n"
            "        \"title\": \"My Task\",\n"
            "        \"brief_file\": \".ops/briefs/lane_1.md\",\n"
            "        \"owned_globs\": [\"src/module.py\"],\n"
            "        \"epic_issue\": 123,\n"
            "        \"ticket_issue\": 456\n"
            "      }\n"
            "    ]\n"
            "  }"
        ),
    )
    p_launch.add_argument("--manifest", "--registry-json", dest="manifest", required=True)
    p_launch.add_argument("--registry-out", default="", help="Optional path to write/update a clean registry JSON of launched conversations")
    p_launch.add_argument("--slot", default="")
    p_launch.add_argument("--project-id", default="")
    p_launch.add_argument("--repo-root", default="")
    p_launch.add_argument("--shifts-dir", default="")
    p_launch.add_argument("--no-central-index", action="store_true", help="Skip mirroring shift card to primary repo central .ops/shifts/ index")
    p_launch.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="", help="Default parent conversation ID for manifest entries omitting parent_conversation_id")
    p_launch.add_argument("--allow-unverified-parent", action="store_true", help="Skip fail-closed validation of explicit --parent-cid (for unit tests/offline bootstrapping)")
    p_launch.add_argument("--force-relaunch", action="store_true")
    p_launch.add_argument("--no-gh-issue", action="store_true", help="Bypass GitHub Epic/Issue binding requirement strictly for repo-meta chores")
    p_launch.add_argument("--allow-peer-takeover", action="store_true", help="Explicitly allow binding a peer-swarm-labeled ticket ONLY after operator reassignment")
    p_launch.add_argument("--allow-glob-overlap", action="store_true", help="Bypass pre-flight owned_globs overlap rejection")
    p_launch.add_argument("--auto-role-layer", action="store_true", help="Auto-prepend DRY pcp/levels/<level>.md + pcp/roles/<role>.md layers ahead of brief")
    p_launch.add_argument("--strict-topology", action="store_true", help="Fail closed (exit 2) when Brooks's Law topology warnings are detected")
    p_launch.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge and specialization selector")
    p_launch.add_argument("--no-auto-overlay", action="store_true", help="Disable fail-open automatic specialist overlay injection")
    p_launch.add_argument("--disk-warn-gb", type=float, default=None, help="Override disk guard warning threshold in GB")
    p_launch.add_argument("--disk-block-gb", type=float, default=None, help="Override disk guard block threshold in GB")
    p_launch.add_argument("--ignore-disk-guard", action="store_true", default=False, help="Downgrade disk guard block to a warning and proceed")
    p_launch.add_argument("--no-worktree-pool", action="store_true", default=False, help="Disable multi-drive disk-aware worktree and cache pool spillover")
    p_launch.set_defaults(func=_cmd_launch)

    p_one = subparsers.add_parser("launch-one", allow_abbrev=False)
    p_one.add_argument("--slot", default="", help="Slot identifier (defaults to 'l0' for --level L0; required for other levels)")
    p_one.add_argument("--title", default="", help="Conversation title (defaults from --goal for --level L0; required for other levels)")
    p_one.add_argument("--model", default="", help="Model slug; defaults from fractalpus.config.json / .ops/fractalpus.json tier routing")
    p_one.add_argument("--tags", default="")
    p_one.add_argument("--brief-file", default="")
    p_one.add_argument("--handoff-from-cid", default="", help="Synthesize and attach a lossless shift handoff capsule from an outgoing conversation ID")
    p_one.add_argument("--output-dir", default="", help="Child-writable output directory (defaults to .ops/shifts/<slot>/ or ops_runtime_dir/runs/<slot>/)")
    p_one.add_argument("--registry-json", default="")
    p_one.add_argument("--project-id", default="")
    p_one.add_argument("--level", default="", help="PCP level (L0|L1|L2|L3|worker); inferred from slot/tags if omitted")
    p_one.add_argument("--role", default="", help=f"PCP role ({'|'.join(COMPOSABLE_ROLES)}); inferred if omitted")
    p_one.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="", help="Parent conversation ID for shift card")
    p_one.add_argument("--allow-unverified-parent", action="store_true", help="Skip fail-closed validation of explicit --parent-cid (for unit tests/offline bootstrapping)")
    p_one.add_argument("--child-manifest", default="", help="Child manifest path recorded in PCP shift card")
    p_one.add_argument("--handoff-file", default="", help="Incoming shift handoff path recorded in PCP shift card")
    p_one.add_argument("--epic", "--epic-issue", dest="epic", default="", help="GitHub Epic number recorded in PCP shift card")
    p_one.add_argument("--issue", "--ticket-issue", dest="issue", default="", help="GitHub Ticket number recorded in PCP shift card")
    p_one.add_argument("--standalone-issue", default="", help="Single GitHub issue number for standalone org/meta tasks without a parent Epic")
    p_one.add_argument("--parent-issue", default="", help="Parent GitHub Epic number for read-only recon / chief_of_staff fast-path launches without a dedicated --issue")
    p_one.add_argument("--pcp-pin", action="append", default=[], help="Initial PCP pin breadcrumb (repeatable)")
    p_one.add_argument("--custom-layer", action="append", default=[], help="Extra PCP layer path or inline note (repeatable)")
    p_one.add_argument("--repo-root", default="", help="Workspace root for shift card index lookup")
    p_one.add_argument("--shifts-dir", default="", help="Override shifts index directory")
    p_one.add_argument("--no-central-index", action="store_true", help="Skip mirroring shift card to primary repo central .ops/shifts/ index")
    p_one.add_argument("--owned-glob", action="append", default=[], help="Repo-relative glob owned by this slot (repeatable; checked against registry for overlaps)")
    p_one.add_argument("--allow-glob-overlap", action="store_true", help="Bypass pre-flight owned_globs overlap rejection")
    p_one.add_argument("--auto-role-layer", action="store_true", help="Auto-prepend DRY pcp/levels/<level>.md + pcp/roles/<role>.md layers ahead of brief")
    p_one.add_argument("--sniper", action="store_true", help="Direct sniper mode for semantically isolated, single-subsystem coherent fixes with disjoint ownership (defaults to L3/builder)")
    p_one.add_argument("--sniper-file", action="append", default=[], help="Target file for sniper mode (repeatable; validated for path hygiene and disjoint ownership, no artificial file-count cap)")
    p_one.add_argument("--allow-l0-model", action="store_true", help="Allow configured L0 model (e.g. gemini-4-neon-xhigh) strictly for L0 shift rotation (--level L0 required)")
    p_one.add_argument("--goal", nargs="?", const=True, default=None, help="For L0 only: invoke real `/goal` on line 1 of CreateConversation prompt (optional directive string; also auto-activated from active .ops/MISSION.json)")
    p_one.add_argument("--retire-old-cid", default="", help="For L0 shift rotation (--level L0): non-recursively retire & archive the previous L0 CID after launch succeeds")
    p_one.add_argument("--no-gh-issue", action="store_true", help="Bypass GitHub Epic/Issue binding requirement strictly for repo-meta chores")
    p_one.add_argument("--allow-peer-takeover", action="store_true", help="Explicitly allow binding a peer-swarm-labeled ticket ONLY after operator reassignment")
    p_one.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge and specialization selector")
    p_one.add_argument("--no-auto-overlay", action="store_true", help="Disable fail-open automatic specialist overlay injection")
    p_one.add_argument("--disk-warn-gb", type=float, default=None, help="Override disk guard warning threshold in GB")
    p_one.add_argument("--disk-block-gb", type=float, default=None, help="Override disk guard block threshold in GB")
    p_one.add_argument("--ignore-disk-guard", action="store_true", default=False, help="Downgrade disk guard block to a warning and proceed")
    p_one.add_argument("--no-worktree-pool", action="store_true", default=False, help="Disable multi-drive disk-aware worktree and cache pool spillover")
    p_one.add_argument("--no-worktree", "--in-place", dest="no_worktree", action="store_true", default=False, help="Disable automatic linked git worktree provisioning for sniper launches (run in-place in repo root)")
    p_one.add_argument("--fast-spawn", action="store_true", default=False, help="Explicit opt-in alias for default-on daemon/warm-pool fast-spawn path")
    p_one.add_argument("--no-fast-spawn", action="store_true", default=False, help="Disable default-on fast-spawn path and always use standard CreateConversation")
    p_one.set_defaults(func=_cmd_launch_one)

    p_sniper = subparsers.add_parser("launch-sniper", allow_abbrev=False, help="Launch a direct L3 sniper conversation for a semantically isolated, single-subsystem fix (delegates to launch-one)")
    p_sniper.add_argument("--slot", required=True)
    p_sniper.add_argument("--title", required=True)
    p_sniper.add_argument("--model", default="", help="Model slug; defaults from fractalpus.config.json / .ops/fractalpus.json tier routing")
    p_sniper.add_argument("--tags", default="l3,sniper")
    p_sniper.add_argument("--brief-file", required=True)
    p_sniper.add_argument("--output-dir", default="", help="Child-writable output directory (defaults to .ops/shifts/<slot>/ or ops_runtime_dir/runs/<slot>/)")
    p_sniper.add_argument("--registry-json", default="")
    p_sniper.add_argument("--project-id", default="")
    p_sniper.add_argument("--level", default="L3")
    p_sniper.add_argument("--role", default="builder")
    p_sniper.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="")
    p_sniper.add_argument("--allow-unverified-parent", action="store_true", help="Skip fail-closed validation of explicit --parent-cid")
    p_sniper.add_argument("--child-manifest", default="")
    p_sniper.add_argument("--handoff-file", default="")
    p_sniper.add_argument("--epic", "--epic-issue", dest="epic", default="")
    p_sniper.add_argument("--issue", "--ticket-issue", dest="issue", default="", help="GitHub issue number (standalone by default when --epic is omitted)")
    p_sniper.add_argument("--standalone-issue", default="", help="Backward-compatible alias for standalone --issue without a parent Epic")
    p_sniper.add_argument("--parent-issue", default="")
    p_sniper.add_argument("--pcp-pin", action="append", default=[])
    p_sniper.add_argument("--custom-layer", action="append", default=[])
    p_sniper.add_argument("--repo-root", default="")
    p_sniper.add_argument("--shifts-dir", default="")
    p_sniper.add_argument("--no-central-index", action="store_true", help="Skip mirroring shift card to primary repo central .ops/shifts/ index")
    p_sniper.add_argument("--owned-glob", action="append", default=[])
    p_sniper.add_argument("--allow-glob-overlap", action="store_true")
    p_sniper.add_argument("--auto-role-layer", action="store_true")
    p_sniper.add_argument("--sniper-file", action="append", default=[], required=True, help="Target file for sniper hotfix (repeatable; validated for path hygiene and disjoint ownership, no artificial file-count cap)")
    p_sniper.add_argument("--no-gh-issue", action="store_true")
    p_sniper.add_argument("--allow-peer-takeover", action="store_true")
    p_sniper.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge and specialization selector")
    p_sniper.add_argument("--no-auto-overlay", action="store_true", help="Disable fail-open automatic specialist overlay injection")
    p_sniper.add_argument("--disk-warn-gb", type=float, default=None, help="Override disk guard warning threshold in GB")
    p_sniper.add_argument("--disk-block-gb", type=float, default=None, help="Override disk guard block threshold in GB")
    p_sniper.add_argument("--ignore-disk-guard", action="store_true", default=False, help="Downgrade disk guard block to a warning and proceed")
    p_sniper.add_argument("--no-worktree-pool", action="store_true", default=False, help="Disable multi-drive disk-aware worktree and cache pool spillover")
    p_sniper.add_argument("--no-worktree", "--in-place", dest="no_worktree", action="store_true", default=False, help="Disable automatic linked git worktree provisioning for sniper launches (run in-place in repo root)")
    p_sniper.add_argument("--fast-spawn", action="store_true", default=False, help="Explicit opt-in alias for default-on daemon/warm-pool fast-spawn path")
    p_sniper.add_argument("--no-fast-spawn", action="store_true", default=False, help="Disable default-on fast-spawn path and always use standard CreateConversation")
    p_sniper.set_defaults(func=_cmd_launch_one, sniper=True, allow_l0_model=False)
