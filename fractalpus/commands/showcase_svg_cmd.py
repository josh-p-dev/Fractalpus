"""Cellular CLI command: ``fractalpus showcase-svg``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.svg_showcase.generator import (
    load_release_pareto_metrics,
    render_architecture_svg,
    render_pareto_svg,
    scan_repo_architecture,
)


def _write_or_print_svg(svg_text: str, out_path: str | None, *, as_json: bool, meta: dict[str, Any]) -> int:
    if out_path:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(svg_text, encoding="utf-8", newline="\n")
        payload = {"ok": True, "out": str(dest), "bytes": len(svg_text.encode("utf-8")), **meta}
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"Wrote {dest} ({payload['bytes']} bytes)")
        return 0

    if as_json:
        payload = {"ok": True, "svg": svg_text, "bytes": len(svg_text.encode("utf-8")), **meta}
        print(json.dumps(payload, indent=2))
    else:
        print(svg_text, end="")
    return 0


def cmd_showcase_svg(args: argparse.Namespace) -> int:
    sub = getattr(args, "svg_subcmd", None)
    as_json = bool(getattr(args, "json", False))

    if sub == "architecture":
        repo_root = Path(getattr(args, "repo_root", ".") or ".").resolve()
        model = scan_repo_architecture(repo_root)
        svg = render_architecture_svg(model, title=getattr(args, "title", None))
        return _write_or_print_svg(
            svg,
            getattr(args, "out", None),
            as_json=as_json,
            meta={
                "kind": "architecture",
                "organs": sum(len(t.organs) for t in model.tiers),
                "modules": model.total_modules,
                "loc": model.total_loc,
                "command_cells": len(model.command_cells),
            },
        )

    if sub == "pareto":
        metrics_path = Path(args.metrics)
        points = load_release_pareto_metrics(metrics_path)
        kwargs: dict[str, Any] = {}
        if getattr(args, "title", None):
            kwargs["title"] = args.title
        if getattr(args, "x_label", None):
            kwargs["x_label"] = args.x_label
        if getattr(args, "y_label", None):
            kwargs["y_label"] = args.y_label
        svg = render_pareto_svg(points, **kwargs)
        return _write_or_print_svg(
            svg,
            getattr(args, "out", None),
            as_json=as_json,
            meta={
                "kind": "pareto",
                "points": len(points),
                "pareto_optimal": sum(1 for p in points if p.is_pareto),
            },
        )

    if sub == "all":
        repo_root = Path(getattr(args, "repo_root", ".") or ".").resolve()
        out_dir = Path(getattr(args, "out_dir", "docs/assets") or "docs/assets")
        out_dir.mkdir(parents=True, exist_ok=True)

        model = scan_repo_architecture(repo_root)
        arch_svg = render_architecture_svg(model)
        arch_path = out_dir / "architecture.svg"
        arch_path.write_text(arch_svg, encoding="utf-8", newline="\n")

        metrics_arg = getattr(args, "metrics", None)
        points = load_release_pareto_metrics(Path(metrics_arg)) if metrics_arg else []
        pareto_svg = render_pareto_svg(points)
        pareto_path = out_dir / "release-pareto.svg"
        pareto_path.write_text(pareto_svg, encoding="utf-8", newline="\n")

        payload = {
            "ok": True,
            "architecture": {
                "out": str(arch_path),
                "bytes": len(arch_svg.encode("utf-8")),
                "organs": sum(len(t.organs) for t in model.tiers),
                "modules": model.total_modules,
            },
            "pareto": {
                "out": str(pareto_path),
                "bytes": len(pareto_svg.encode("utf-8")),
                "points": len(points),
                "pareto_optimal": sum(1 for p in points if p.is_pareto),
            },
        }
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"Wrote {arch_path} ({payload['architecture']['bytes']} bytes)")
            print(f"Wrote {pareto_path} ({payload['pareto']['bytes']} bytes)")
        return 0

    print("Usage: fractalpus showcase-svg {architecture|pareto|all}")
    return 2


def register_parser(subparsers: Any) -> Any:
    p = subparsers.add_parser(
        "showcase-svg",
        help="Generate deterministic, privacy-safe living architecture & release Pareto SVGs",
    )
    sub = p.add_subparsers(dest="svg_subcmd")

    p_arch = sub.add_parser("architecture", help="Render living architecture SVG from live repo layout")
    p_arch.add_argument("--repo-root", default=".", help="Repository root directory to introspect")
    p_arch.add_argument("--out", default=None, help="Output SVG path (prints to stdout if omitted)")
    p_arch.add_argument("--title", default=None, help="Optional custom SVG title")
    p_arch.add_argument("--json", action="store_true", help="Emit JSON metadata summary")
    p_arch.set_defaults(func=cmd_showcase_svg)

    p_pareto = sub.add_parser("pareto", help="Render release-over-release Pareto frontier SVG")
    p_pareto.add_argument("--metrics", required=True, help="Path to JSON or JSONL release metrics file")
    p_pareto.add_argument("--out", default=None, help="Output SVG path (prints to stdout if omitted)")
    p_pareto.add_argument("--title", default=None, help="Optional custom chart title")
    p_pareto.add_argument("--x-label", default=None, help="Optional custom X-axis label")
    p_pareto.add_argument("--y-label", default=None, help="Optional custom Y-axis label")
    p_pareto.add_argument("--json", action="store_true", help="Emit JSON metadata summary")
    p_pareto.set_defaults(func=cmd_showcase_svg)

    p_all = sub.add_parser("all", help="Render both living architecture and Pareto SVGs into an output directory")
    p_all.add_argument("--repo-root", default=".", help="Repository root directory to introspect")
    p_all.add_argument("--metrics", default=None, help="Optional path to JSON or JSONL release metrics file")
    p_all.add_argument("--out-dir", required=True, help="Output directory for generated SVGs")
    p_all.add_argument("--json", action="store_true", help="Emit JSON metadata summary")
    p_all.set_defaults(func=cmd_showcase_svg)

    p.set_defaults(func=cmd_showcase_svg)
    return p


COMMAND_SPEC = CommandSpec(
    name="showcase-svg",
    help="Generate deterministic, privacy-safe living architecture & release Pareto SVGs",
    register_parser=register_parser,
    handler=cmd_showcase_svg,
    group="docs",
)
