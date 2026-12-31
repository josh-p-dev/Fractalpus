"""Self-registering CLI command cell: `fractalpus skill-config`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def _coerce_cli_value(raw: str) -> Any:
    text = raw.strip()
    if text.lower() in ("true", "false", "null"):
        return json.loads(text.lower())
    if text and (text[0] in "[{\"" or text[0].isdigit() or (text[0] == "-" and len(text) > 1 and text[1].isdigit())):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return raw
    return raw


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
        return
    if isinstance(payload, dict):
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        print(str(payload))


def _resolve_repo_root(raw: str | None) -> Path:
    return Path(raw).resolve() if raw else Path.cwd().resolve()


def _cmd_show(args: argparse.Namespace) -> int:
    from fractalpus.skill_prefs.store import (
        list_all_skill_configs,
        resolve_skill_config,
    )

    repo_root = _resolve_repo_root(args.repo_root)
    if args.skill:
        data = resolve_skill_config(args.skill, repo_root=repo_root)
    else:
        data = list_all_skill_configs(repo_root=repo_root)
    _emit(data, as_json=bool(args.json))
    return 0


def _cmd_get(args: argparse.Namespace) -> int:
    from fractalpus.skill_prefs.store import resolve_skill_config

    repo_root = _resolve_repo_root(args.repo_root)
    data = resolve_skill_config(args.skill, repo_root=repo_root)
    _emit(data, as_json=bool(args.json))
    return 0


def _deep_merge_dicts(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``overlay`` into a shallow copy of ``base``."""
    merged = dict(base)
    for k, v in overlay.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge_dicts(merged[k], v)
        else:
            merged[k] = v
    return merged


def _parse_set_assignment(raw: str) -> tuple[list[str], Any]:
    """Parse ``key=value`` (supporting dotted paths like ``a.b.c=true``)."""
    if "=" not in raw:
        raise ValueError(f"invalid --set {raw!r}: expected KEY=VALUE")
    raw_key, raw_val = raw.split("=", 1)
    key = raw_key.strip()
    if not key:
        raise ValueError(f"invalid --set {raw!r}: key cannot be empty")
    segments = [seg.strip() for seg in key.split(".")]
    if any(not seg for seg in segments):
        raise ValueError(f"invalid --set {raw!r}: empty path segment in {key!r}")
    return segments, _coerce_cli_value(raw_val)


def _set_nested_path(target: dict[str, Any], segments: list[str], value: Any) -> None:
    """Set a value at a dotted path inside ``target``, creating intermediate dicts."""
    cur = target
    for seg in segments[:-1]:
        existing = cur.get(seg)
        if not isinstance(existing, dict):
            existing = {}
            cur[seg] = existing
        cur = existing
    cur[segments[-1]] = value


def _cmd_set(args: argparse.Namespace) -> int:
    from fractalpus.skill_prefs.store import (
        SecretValueError,
        load_prefs_file,
        resolve_global_prefs_path,
        resolve_repo_prefs_path,
        save_skill_config,
    )

    repo_root = _resolve_repo_root(args.repo_root)
    patch: dict[str, Any] = {}
    has_nested_update = False

    json_file = getattr(args, "json_file", None)
    if json_file:
        try:
            if json_file == "-":
                raw_file_text = sys.stdin.read()
            else:
                raw_file_text = Path(json_file).read_text(encoding="utf-8-sig")
            parsed_file = json.loads(raw_file_text)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"error: invalid --json-file {json_file!r}: {exc}", file=sys.stderr)
            return 2
        if not isinstance(parsed_file, dict):
            print("error: --json-file must contain a JSON object", file=sys.stderr)
            return 2
        if any(isinstance(v, dict) for v in parsed_file.values()):
            has_nested_update = True
        patch = _deep_merge_dicts(patch, parsed_file)

    if args.json_patch:
        try:
            parsed = json.loads(args.json_patch)
        except json.JSONDecodeError as exc:
            print(f"error: invalid --json-patch: {exc}", file=sys.stderr)
            return 2
        if not isinstance(parsed, dict):
            print("error: --json-patch must be a JSON object", file=sys.stderr)
            return 2
        if any(isinstance(v, dict) for v in parsed.values()):
            has_nested_update = True
        patch = _deep_merge_dicts(patch, parsed)

    if args.key is not None:
        if args.value is None:
            print("error: --value is required when --key is provided", file=sys.stderr)
            return 2
        if "." in args.key:
            segments = [seg.strip() for seg in args.key.split(".")]
            if any(not seg for seg in segments):
                print(f"error: invalid --key {args.key!r}: empty path segment", file=sys.stderr)
                return 2
            _set_nested_path(patch, segments, _coerce_cli_value(args.value))
            has_nested_update = True
        else:
            patch[args.key] = _coerce_cli_value(args.value)

    set_items = list(getattr(args, "set_items", None) or [])
    for item in set_items:
        try:
            segments, coerced = _parse_set_assignment(item)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if len(segments) > 1:
            has_nested_update = True
        _set_nested_path(patch, segments, coerced)

    if not patch and not args.mark_onboarded:
        print(
            "error: provide --set KEY=VALUE, --json-file, --key/--value, --json-patch, or --mark-onboarded",
            file=sys.stderr,
        )
        return 2

    if has_nested_update:
        # Preserve sibling keys inside existing nested dicts (save_skill_config uses shallow dict.update).
        target_path = (
            resolve_repo_prefs_path(repo_root)
            if args.scope == "repo"
            else resolve_global_prefs_path()
        )
        existing_doc = load_prefs_file(target_path)
        existing_entry = existing_doc.get("skills", {}).get(args.skill.strip().lower(), {})
        existing_cfg = existing_entry.get("config", {}) if isinstance(existing_entry, dict) else {}
        if isinstance(existing_cfg, dict):
            seeded: dict[str, Any] = {}
            for top_key, val in patch.items():
                if isinstance(val, dict) and isinstance(existing_cfg.get(top_key), dict):
                    seeded[top_key] = _deep_merge_dicts(existing_cfg[top_key], val)
                else:
                    seeded[top_key] = val
            patch = seeded

    try:
        result = save_skill_config(
            args.skill,
            patch,
            scope=args.scope,
            repo_root=repo_root,
            mark_onboarded=bool(args.mark_onboarded),
        )
    except (SecretValueError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    _emit(result, as_json=bool(args.json))
    return 0


def _cmd_reset(args: argparse.Namespace) -> int:
    from fractalpus.skill_prefs.store import reset_skill_config

    repo_root = _resolve_repo_root(args.repo_root)
    result = reset_skill_config(args.skill, scope=args.scope, repo_root=repo_root)
    _emit(result, as_json=bool(args.json))
    return 0


def _cmd_schema(args: argparse.Namespace) -> int:
    from fractalpus.skill_prefs.schemas import (
        SKILL_SCHEMAS,
        SUPPORTED_SKILLS,
        get_skill_schema,
    )

    if args.skill:
        try:
            data: Any = get_skill_schema(args.skill)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    else:
        data = {
            "supported_skills": list(SUPPORTED_SKILLS),
            "schemas": {name: get_skill_schema(name) for name in SKILL_SCHEMAS},
        }
    _emit(data, as_json=bool(args.json))
    return 0


def _cmd_parse_nl(args: argparse.Namespace) -> int:
    from fractalpus.skill_prefs.nl_parser import parse_nl_overrides

    result = parse_nl_overrides(args.skill, args.prompt, use_s2=bool(args.use_s2))
    _emit(result, as_json=bool(args.json))
    return 0


def _cmd_onboard_plan(args: argparse.Namespace) -> int:
    from fractalpus.skill_prefs.nl_parser import parse_nl_overrides
    from fractalpus.skill_prefs.schemas import build_onboarding_plan
    from fractalpus.skill_prefs.store import resolve_skill_config

    repo_root = _resolve_repo_root(args.repo_root)
    resolved = resolve_skill_config(args.skill, repo_root=repo_root)
    nl_parsed = parse_nl_overrides(args.skill, args.prompt or "") if args.prompt else None
    nl_overrides = nl_parsed["overrides"] if nl_parsed else {}
    force = bool(args.force) or bool(nl_parsed and nl_parsed.get("reconfigure_requested"))

    # Only treat explicitly configured (repo/global) keys as existing answers
    existing_configured = {
        k: v
        for k, v in resolved["effective_config"].items()
        if resolved["sources"].get(k) in ("repo", "global", "explicit")
    }

    try:
        plan = build_onboarding_plan(
            args.skill,
            existing_config=existing_configured,
            nl_overrides=nl_overrides,
            onboarded=bool(resolved["onboarded"]),
            force=force,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if nl_parsed is not None:
        plan["nl_parsed"] = nl_parsed
    _emit(plan, as_json=bool(args.json))
    return 0


def _cmd_graph(args: argparse.Namespace) -> int:
    from fractalpus.skills_mesh import build_skill_graph, validate_skill_graph

    raw_repo = getattr(args, "repo", None) or getattr(args, "repo_root", None)
    repo_root = _resolve_repo_root(raw_repo)
    graph = build_skill_graph(repo_root)
    report = validate_skill_graph(repo_root)
    payload = {
        "graph": graph.to_dict(),
        "validation": report.to_dict(),
    }
    if getattr(args, "json", False):
        _emit(payload, as_json=True)
    else:
        print(report.summary)
        if report.dangling_edges:
            print("Dangling edges:")
            for edge in report.dangling_edges:
                print(f"  - {edge.source} -> {edge.target} (line {edge.line_number})")
        if report.dead_end_cycles:
            print("Dead-end cycles:")
            for cycle in report.dead_end_cycles:
                print(f"  - {' <-> '.join(cycle)}")
    return 0 if report.valid else 1


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "skill-config",
        help="Manage durable Fractalpus skill preferences and onboarding",
    )
    sub = p.add_subparsers(dest="skill_config_action")

    p_show = sub.add_parser("show", help="Show effective skill preferences")
    p_show.add_argument("--skill", default=None, help="Optional single skill name")
    p_show.add_argument("--repo-root", default=None, help="Repository root path")
    p_show.add_argument("--json", action="store_true", help="Emit JSON output")
    p_show.set_defaults(func=_cmd_show)

    p_get = sub.add_parser("get", help="Get effective preferences for a skill")
    p_get.add_argument("skill", help="Skill name")
    p_get.add_argument("--repo-root", default=None, help="Repository root path")
    p_get.add_argument("--json", action="store_true", help="Emit JSON output")
    p_get.set_defaults(func=_cmd_get)

    p_set = sub.add_parser("set", help="Set durable preferences for a skill")
    p_set.add_argument("skill", help="Skill name")
    p_set.add_argument("--scope", choices=("repo", "global"), default="repo", help="Persistence scope")
    p_set.add_argument("--key", default=None, help="Single config key to set")
    p_set.add_argument("--value", default=None, help="Value for --key")
    p_set.add_argument(
        "--set",
        dest="set_items",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Set a config key=value (supports dotted paths like a.b=val, repeatable, PowerShell-safe)",
    )
    p_set.add_argument(
        "--json-file",
        dest="json_file",
        default=None,
        metavar="PATH",
        help="Path to a JSON file containing a config patch object (or '-' for stdin)",
    )
    p_set.add_argument("--json-patch", default=None, help="JSON object of config keys to merge")
    p_set.add_argument("--mark-onboarded", action="store_true", help="Mark skill as onboarded")
    p_set.add_argument("--repo-root", default=None, help="Repository root path")
    p_set.add_argument("--json", action="store_true", help="Emit JSON output")
    p_set.set_defaults(func=_cmd_set)

    p_reset = sub.add_parser("reset", help="Reset persisted preferences for a skill")
    p_reset.add_argument("skill", help="Skill name")
    p_reset.add_argument("--scope", choices=("repo", "global", "all"), default="repo", help="Scope to reset")
    p_reset.add_argument("--repo-root", default=None, help="Repository root path")
    p_reset.add_argument("--json", action="store_true", help="Emit JSON output")
    p_reset.set_defaults(func=_cmd_reset)

    p_schema = sub.add_parser("schema", help="Inspect onboarding schemas for user-facing skills")
    p_schema.add_argument("skill", nargs="?", default=None, help="Optional skill name")
    p_schema.add_argument("--json", action="store_true", help="Emit JSON output")
    p_schema.set_defaults(func=_cmd_schema)

    p_nl = sub.add_parser("parse-nl", help="Parse natural-language prompt into typed skill overrides")
    p_nl.add_argument("skill", help="Skill name")
    p_nl.add_argument("--prompt", required=True, help="Natural-language user prompt")
    p_nl.add_argument("--use-s2", action="store_true", help="Allow opt-in OpenRouter S2 fallback")
    p_nl.add_argument("--repo-root", default=None, help="Repository root path")
    p_nl.add_argument("--json", action="store_true", help="Emit JSON output")
    p_nl.set_defaults(func=_cmd_parse_nl)

    p_plan = sub.add_parser("onboard-plan", help="Build multi-round ask_question onboarding plan")
    p_plan.add_argument("skill", help="Skill name")
    p_plan.add_argument("--prompt", default=None, help="Optional natural-language prompt")
    p_plan.add_argument("--force", action="store_true", help="Force full onboarding even if already onboarded")
    p_plan.add_argument("--repo-root", default=None, help="Repository root path")
    p_plan.add_argument("--json", action="store_true", help="Emit JSON output")
    p_plan.set_defaults(func=_cmd_onboard_plan)

    p_graph = sub.add_parser("graph", help="Build and validate the dynamic skill handoff graph")
    p_graph.add_argument("--repo", "--repo-root", dest="repo", default=None, help="Repository root path")
    p_graph.add_argument("--json", action="store_true", help="Emit JSON output")
    p_graph.set_defaults(func=_cmd_graph)

    p.set_defaults(func=cmd_skill_config)
    return p


def cmd_skill_config(args: argparse.Namespace) -> int:
    action = getattr(args, "skill_config_action", None)
    if not action:
        print("usage: fractalpus skill-config {show,get,set,reset,schema,parse-nl,onboard-plan,graph}", file=sys.stderr)
        return 2
    handler = getattr(args, "func", None)
    if callable(handler) and handler is not cmd_skill_config:
        return int(handler(args))
    return 2


COMMAND_SPEC = CommandSpec(
    name="skill-config",
    help="Manage durable Fractalpus skill preferences and onboarding",
    register_parser=register_parser,
    handler=cmd_skill_config,
    group="config",
)
