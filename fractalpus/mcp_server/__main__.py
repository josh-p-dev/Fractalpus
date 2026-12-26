"""CLI entrypoint for ``python -m fractalpus.mcp_server [--repo-root PATH]``."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from .server import serve_stdio


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.mcp_server",
        description="Run the Fractalpus zero-dependency stdio JSON-RPC 2.0 MCP server.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root path for MCP tool execution (defaults to current working directory).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return serve_stdio(repo_root=args.repo_root)


if __name__ == "__main__":
    sys.exit(main())
