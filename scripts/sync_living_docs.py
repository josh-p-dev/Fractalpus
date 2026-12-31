# ruff: noqa: F401
"""Thin backward-compatible CLI and import facade for 3-Gear Living Docs sync.

Delegates execution to ``fractalpus.docs_sync.pipeline.run_living_docs_pipeline``
while preserving legacy S0 symbol exports across direct CLI and module imports.
"""

from __future__ import annotations

import argparse
import importlib.util as _importlib_util
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Ensure fractalpus.docs_sync is importable whether invoked as scripts.sync_living_docs,
# sync_living_docs (scripts/ on sys.path), or python -B scripts/sync_living_docs.py from any cwd.
_repo_root_path = Path(__file__).resolve().parents[1]
if (_repo_root_path / "fractalpus" / "docs_sync").is_dir():
    _repo_root_str = str(_repo_root_path)
    if sys.path[:1] != [_repo_root_str]:
        if _repo_root_str in sys.path:
            sys.path.remove(_repo_root_str)
        sys.path.insert(0, _repo_root_str)
    _existing_pkg = sys.modules.get("fractalpus")
    _local_pkg_dir = str(_repo_root_path / "fractalpus")
    if (
        _existing_pkg is not None
        and hasattr(_existing_pkg, "__path__")
        and _local_pkg_dir not in _existing_pkg.__path__
    ):
        _existing_pkg.__path__.insert(0, _local_pkg_dir)

try:
    import fractalpus.docs_sync.s0_facts as _s0_facts
except ModuleNotFoundError:
    _pkg_init = _repo_root_path / "fractalpus" / "__init__.py"
    if _pkg_init.is_file():
        if "fractalpus" not in sys.modules:
            _pkg_spec = _importlib_util.spec_from_file_location(
                "fractalpus",
                _pkg_init,
                submodule_search_locations=[str(_repo_root_path / "fractalpus")],
            )
            if _pkg_spec is not None and _pkg_spec.loader is not None:
                _pkg_mod = _importlib_util.module_from_spec(_pkg_spec)
                sys.modules["fractalpus"] = _pkg_mod
                _pkg_spec.loader.exec_module(_pkg_mod)
        else:
            _existing_pkg = sys.modules["fractalpus"]
            _local_pkg_dir = str(_repo_root_path / "fractalpus")
            if (
                hasattr(_existing_pkg, "__path__")
                and _local_pkg_dir not in _existing_pkg.__path__
            ):
                _existing_pkg.__path__.insert(0, _local_pkg_dir)
    import fractalpus.docs_sync.s0_facts as _s0_facts

from fractalpus.docs_sync.pipeline import run_living_docs_pipeline
from fractalpus.docs_sync.s0_facts import (
    _GENERATORS,
    DEFAULT_CLI_COUNT,
    DEFAULT_LEVEL_COUNT,
    DEFAULT_REPO_SLUG,
    DEFAULT_ROLE_COUNT,
    DEFAULT_SCRIPT_COUNT,
    DEFAULT_SKILL_COUNT,
    MANIFEST_REL_PATH,
    REMEDIATION_COMMAND,
    _apply_doc_rewrites,
    _atomic_write_lf,
    _check_anti_theater_invariants,
    _collect_capability_index,
    _compile_marker_pattern,
    _default_repo_root,
    _extract_cli_cell_register_parser_subcommands_ast,
    _extract_cli_subcommands_ast,
    _extract_command_cell_subcommands_ast,
    _load_truth_patterns,
    _make_match,
    _make_mismatch,
    _normalize_newlines,
    _normalize_version,
    _read_config_defaults,
    _render_config_defaults,
    _render_slash_commands,
    collect_canonical_facts,
    discover_blood_crates,
    discover_primary_cli_domains,
    discover_top_level_cli_commands,
    load_manifest,
    load_truth_invariant_patterns,
)
from fractalpus.docs_sync.s0_facts import check_s0_doc_content as _check_doc_content

VALID_SLASH_COMMAND_SURFACES: frozenset[str] = frozenset(
    {"github_doc", "antigravity_internal"}
)


def render_slash_commands_for_surface(
    facts: dict[str, Any],
    *,
    surface: str = "antigravity_internal",
) -> str:
    """Render user-invocable slash commands for a target documentation surface.

    - ``"github_doc"``: clean ``/cmd`` tokens for human-facing GitHub docs
      (``README.md``, ``llms.txt``, ``docs/**/*.md``).
    - ``"antigravity_internal"``: canonical ``[cmd](slashCommand;cmd)`` links
      for Antigravity-internal surfaces (``rules/AGENTS.md``, skills, PCP).
    """
    if surface not in VALID_SLASH_COMMAND_SURFACES:
        raise ValueError(
            f"Unsupported slash command surface {surface!r}; "
            f"expected one of {sorted(VALID_SLASH_COMMAND_SURFACES)}"
        )
    if surface == "antigravity_internal":
        return _render_slash_commands(facts)

    raw_skills = (
        facts.get("user_invocable_skills")
        if "user_invocable_skills" in facts
        else facts.get("skills")
    )
    skills = sorted(
        {str(s).strip() for s in (raw_skills or []) if isinstance(s, str) and s.strip()}
    )
    if not skills:
        return "_No user-invocable `skills/*/SKILL.md` commands discovered._"
    return " · ".join(f"/{skill}" for skill in skills)


def sync_living_docs(
    repo_root: Path,
    *,
    write: bool = False,
    expected_version: str | None = None,
    offline: bool = False,
    force_s2_audit: bool = False,
    ask_pack_fn: Callable[..., Any] | None = None,
    s2_client: Any | None = None,
) -> dict[str, Any]:
    """Run the 3-Gear Living Docs pipeline (S0 -> S1 Jev -> S2 DeepSeek)."""
    return run_living_docs_pipeline(
        repo_root,
        write=write,
        expected_version=expected_version,
        offline=offline,
        force_s2_audit=force_s2_audit,
        ask_pack_fn=ask_pack_fn,
        s2_client=s2_client,
    )


def check_living_docs(
    repo_root: Path,
    *,
    expected_version: str | None = None,
    offline: bool = False,
    force_s2_audit: bool = False,
    ask_pack_fn: Callable[..., Any] | None = None,
    s2_client: Any | None = None,
) -> dict[str, Any]:
    """Read-only wrapper verifying living docs match canonical facts and invariants."""
    return sync_living_docs(
        repo_root,
        write=False,
        expected_version=expected_version,
        offline=offline,
        force_s2_audit=force_s2_audit,
        ask_pack_fn=ask_pack_fn,
        s2_client=s2_client,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="3-Gear living-docs generator and fail-closed semantic drift checker."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--write",
        action="store_true",
        help="Atomically regenerate headers, versioned lines, autogen blocks, and S2 repairs (UTF-8 LF).",
    )
    mode_group.add_argument(
        "--check",
        action="store_true",
        help="Read-only drift verification (default).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON result to stdout.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root directory (defaults to repo containing scripts/).",
    )
    parser.add_argument(
        "--expected-version",
        type=str,
        default=None,
        help="Optional SemVer override (defaults to pyproject.toml).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Skip hosted S1 (Jev) and S2 (OpenRouter) calls; run S0 checks only.",
    )
    parser.add_argument(
        "--force-s2-audit",
        action="store_true",
        help="Run S2 DeepSeek neighborhood prose audit even if S1 reports no findings.",
    )
    return parser


def _format_text_report(result: dict[str, Any]) -> str:
    lines = [
        (
            f"living-docs sync: status={result['status']} mode={result['mode']} "
            f"engine={result.get('engine', 'unknown')} "
            f"version=v{result['expected_version']} docs={len(result['docs_checked'])} "
            f"updated={len(result['updated_files'])} matches={len(result['matches'])} "
            f"mismatches={len(result['mismatches'])} "
            f"jev={result.get('jev_status', 'n/a')} s2={result.get('s2_status', 'n/a')}"
        )
    ]
    for path in result["updated_files"]:
        lines.append(f"  UPDATED: {path}")
    for err in result["mismatches"]:
        lines.append(
            f"  DRIFT {err['file']}:{err['line']} [{err['label']}] "
            f"found={err['found']!r} expected={err['expected']!r} | {err['hint']}"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve() if args.repo_root is not None else _default_repo_root()
    result = sync_living_docs(
        repo_root,
        write=bool(args.write),
        expected_version=args.expected_version,
        offline=bool(args.offline),
        force_s2_audit=bool(args.force_s2_audit),
    )
    if args.json:
        public_result = dict(result)
        public_result["mismatches"] = [
            {k: v for k, v in item.items() if not str(k).startswith("_")}
            if isinstance(item, dict)
            else item
            for item in result.get("mismatches", [])
        ]
        sys.stdout.write(json.dumps(public_result, indent=2) + "\n")
    else:
        sys.stdout.write(_format_text_report(result))
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
