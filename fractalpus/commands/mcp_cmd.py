"""Cellular CLI command for Fractalpus Living-Organism MCP Server & GitHub Actions Bridge."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.bridges.gh_actions_bridge import (
    DEFAULT_WORKFLOW_REL_PATH,
    WorkflowGenConfig,
    generate_gh_actions_workflow,
    validate_workflow_yaml,
    write_gh_actions_workflow,
)
from fractalpus.commands import CommandSpec
from fractalpus.commands.mcp_install_cmd import (
    cmd_mcp_install,
    register_install_subparser,
)
from fractalpus.mcp_server.curated_profiles import (
    PROFILE_CORE8,
    PROFILE_FULL,
    filter_tools_for_profile,
    resolve_profile,
)
from fractalpus.mcp_server.server import serve_stdio
from fractalpus.mcp_server.tools import MCPToolError, call_tool, list_tools


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "mcp",
        help="Living-Organism MCP server (stdio JSON-RPC 2.0) and GitHub Actions bridge",
    )
    mcp_sub = parser.add_subparsers(dest="mcp_action", metavar="<action>")

    p_serve = mcp_sub.add_parser("serve", help="Start stdio JSON-RPC 2.0 MCP server")
    p_serve.add_argument(
        "--repo-root", default=None, help="Repository root path (default: cwd)"
    )
    p_serve.add_argument(
        "--profile",
        default=None,
        choices=[PROFILE_CORE8, PROFILE_FULL],
        help="Tool surface profile (core8 for token-lean IDE sessions, full for all tools)",
    )
    p_serve.add_argument(
        "--native",
        action="store_true",
        help="Route through the native Blood MCP server when available",
    )

    p_list = mcp_sub.add_parser("list-tools", help="List registered MCP tools")
    p_list.add_argument(
        "--profile",
        default=None,
        choices=[PROFILE_CORE8, PROFILE_FULL],
        help="Filter listed tools by profile (core8 or full)",
    )
    p_list.add_argument(
        "--json", action="store_true", dest="as_json", help="Emit JSON output"
    )

    register_install_subparser(mcp_sub)

    p_call = mcp_sub.add_parser("call", help="Invoke a registered MCP tool directly")
    p_call.add_argument("tool_name", help="Name of the registered MCP tool")
    p_call.add_argument(
        "--args-json", default="{}", help="JSON object of tool arguments"
    )
    p_call.add_argument(
        "--repo-root", default=None, help="Repository root path (default: cwd)"
    )

    p_gh = mcp_sub.add_parser(
        "gh-action-gen", help="Generate self-healing GitHub Actions guard workflow"
    )
    p_gh.add_argument(
        "--out",
        default=None,
        help=f"Output path (default: {DEFAULT_WORKFLOW_REL_PATH})",
    )
    p_gh.add_argument(
        "--repo-root", default=None, help="Repository root path (default: cwd)"
    )
    p_gh.add_argument(
        "--python-version", default="3.11", help="Python version for workflow"
    )
    p_gh.add_argument(
        "--enable-self-heal",
        action="store_true",
        default=False,
        help="Enable self-healing CI triage job",
    )
    p_gh.add_argument(
        "--fail-on-warn",
        action="store_true",
        default=False,
        help="Pass --strict to fractalpus doctor",
    )
    p_gh.add_argument(
        "--install-spec", default="fractalpus", help="pip install spec for Fractalpus"
    )
    p_gh.add_argument(
        "--json", action="store_true", dest="as_json", help="Emit JSON output"
    )

    parser.set_defaults(func=cmd_mcp)
    return parser


def cmd_mcp(args: argparse.Namespace) -> int:
    action = getattr(args, "mcp_action", None)
    if not action:
        print(
            "Usage: fractalpus mcp {serve|list-tools|call|install|gh-action-gen}",
            file=sys.stderr,
        )
        return 2

    if action == "install":
        return cmd_mcp_install(args)

    if action == "serve":
        from fractalpus.cli_native_portal import (
            is_native_first_enabled,
            try_native_cli_hotpath,
        )

        want_native = bool(getattr(args, "native", False))
        profile = getattr(args, "profile", None)
        if want_native or is_native_first_enabled():
            forwarded = ["mcp", "serve"]
            if want_native:
                forwarded.append("--native")
            if getattr(args, "repo_root", None):
                forwarded.extend(["--repo-root", str(args.repo_root)])
            if profile:
                forwarded.extend(["--profile", str(profile)])
            native_rc = try_native_cli_hotpath(forwarded)
            if native_rc is not None:
                return int(native_rc)
        return serve_stdio(repo_root=args.repo_root, profile=profile)

    if action == "list-tools":
        active_profile = resolve_profile(getattr(args, "profile", None))
        tools = filter_tools_for_profile(list_tools(), active_profile)
        if getattr(args, "as_json", False):
            print(
                json.dumps(
                    {"profile": active_profile, "tools": tools},
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            for t in tools:
                print(f"{t['name']}: {t['description']}")
        return 0

    if action == "call":
        try:
            parsed_args = json.loads(args.args_json or "{}")
            if not isinstance(parsed_args, dict):
                raise ValueError("--args-json must decode to a JSON object.")
            result = call_tool(args.tool_name, parsed_args, repo_root=args.repo_root)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        except (MCPToolError, ValueError, json.JSONDecodeError) as exc:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            return 1

    if action == "gh-action-gen":
        repo_root = (
            Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
        )
        cfg = WorkflowGenConfig(
            python_version=str(args.python_version),
            enable_self_heal=bool(args.enable_self_heal),
            fail_on_warn=bool(args.fail_on_warn),
            install_spec=str(args.install_spec),
        )
        if args.out is not None:
            receipt = write_gh_actions_workflow(
                repo_root, out_path=args.out, config=cfg
            )
            if getattr(args, "as_json", False):
                print(json.dumps(receipt, indent=2, sort_keys=True))
            else:
                print(f"Wrote {receipt['path']} ({receipt['bytes']} bytes)")
            return 0

        content = generate_gh_actions_workflow(cfg)
        validation = validate_workflow_yaml(content)
        if getattr(args, "as_json", False):
            print(
                json.dumps(
                    {"workflow": content, "validation": validation},
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            sys.stdout.write(content)
        return 0 if validation["valid"] else 1

    print(f"Unknown mcp action: {action}", file=sys.stderr)
    return 2


COMMAND_SPEC = CommandSpec(
    name="mcp",
    help="Living-Organism MCP server (stdio JSON-RPC 2.0) and GitHub Actions bridge",
    register_parser=register_parser,
    handler=cmd_mcp,
    group="bridges",
)
