"""CLI command cell for the dynamic skills reflex mesh manifest indexer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.skills_mesh.manifest_indexer import (
    build_skills_mesh_index,
    load_skills_mesh_index,
    write_skills_mesh_index,
)


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "skills-mesh",
        help="Build, write, or inspect the dynamic SKILL.md reflex mesh index.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root to scan for skills/*/SKILL.md and .ops/skills/*/SKILL.md.",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Write the index atomically to .ops/skills_mesh_index.json.",
    )
    parser.add_argument(
        "--load",
        action="store_true",
        help="Load an existing .ops/skills_mesh_index.json instead of rebuilding.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional custom output path when using --write or --load.",
    )
    parser.set_defaults(func=cmd_skills_mesh)
    return parser


def cmd_skills_mesh(args: Any) -> int:
    repo_root = Path(getattr(args, "repo_root", ".")).resolve()
    output_arg = getattr(args, "output", None)
    output_path = Path(output_arg).resolve() if output_arg else None

    if getattr(args, "load", False):
        data = load_skills_mesh_index(repo_root, index_path=output_path)
        if data is None:
            print(json.dumps({"ok": False, "error": "skills_mesh_index_not_found"}))
            return 1
        print(json.dumps(data, indent=2, sort_keys=True))
        return 0

    if getattr(args, "write", False):
        target, data = write_skills_mesh_index(repo_root, output_path=output_path)
        print(
            json.dumps(
                {
                    "ok": True,
                    "output_path": str(target),
                    "node_count": data["node_count"],
                    "edge_count": data["edge_count"],
                    "content_sha256": data["content_sha256"],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    data = build_skills_mesh_index(repo_root)
    print(json.dumps(data, indent=2, sort_keys=True))
    return 0


COMMAND_SPEC = CommandSpec(
    name="skills-mesh",
    help="Build, write, or inspect the dynamic SKILL.md reflex mesh index.",
    register_parser=register_parser,
    handler=cmd_skills_mesh,
    group="skills",
)
