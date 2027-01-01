"""Backward-compatible drop-in CLI alias cell for ``fractalpus smartscripts``.

Routes legacy/overlapping SmartScript CLI verbs onto the canonical
``fractalpus smartscripts`` entrypoint without modifying ``smartscripts_cmd.py``
or ``cli_cells/__init__.py``.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from fractalpus.commands.cli_cells._shared import _cli_attr, _normalize_exit_code

PRIORITY = 40

# Alias verb -> canonical ``fractalpus smartscripts`` subcommand prefix.
SMARTSCRIPT_CLI_ALIASES: dict[str, tuple[str, ...]] = {
    "script": (),
    "hunt-smartscripts": ("hunt",),
    "script-hunt": ("hunt",),
    "nozzle": ("nozzle",),
    "depot": ("depot",),
    "smartscript-compile": ("compile",),
    "smartscript-bench": ("bench",),
    "smartscript-compound": ("compound",),
    "smartscript-heal": ("heal",),
    "smartscript-native": ("native",),
}

_QUIET_FLAGS: frozenset[str] = frozenset({"--json", "-h", "--help"})


def _should_emit_alias_hint(argv: list[str]) -> bool:
    """Emit deprecation hints only when JSON stdout purity and help text are safe."""
    return not any(tok in _QUIET_FLAGS for tok in argv)


def _canonical_label(alias: str) -> str:
    prefix = SMARTSCRIPT_CLI_ALIASES[alias]
    if prefix:
        return f"fractalpus smartscripts {' '.join(prefix)}"
    return "fractalpus smartscripts"


def _get_smartscripts_dispatcher() -> Any:
    override = _cli_attr("_dispatch_smartscripts", None)
    if callable(override):
        return override
    from fractalpus.commands.cli_cells import passthrough_cell

    return passthrough_cell._dispatch_smartscripts


def _dispatch_alias(alias: str, forwarded: list[str]) -> int:
    prefix = SMARTSCRIPT_CLI_ALIASES[alias]
    if _should_emit_alias_hint(forwarded):
        sys.stderr.write(
            f"[deprecated] `fractalpus {alias}` is an alias for `{_canonical_label(alias)}`\n"
        )
    dispatcher = _get_smartscripts_dispatcher()
    return _normalize_exit_code(dispatcher([*prefix, *forwarded]))


def _make_alias_handler(alias: str, dest: str) -> Any:
    def _handler(args: argparse.Namespace) -> int:
        forwarded = list(getattr(args, dest, []) or [])
        return _dispatch_alias(alias, forwarded)

    return _handler


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    """Route overlapping SmartScript alias verbs to ``fractalpus smartscripts``."""
    if not raw_argv:
        return None
    lead = raw_argv[0]
    if lead not in SMARTSCRIPT_CLI_ALIASES:
        return None
    return _dispatch_alias(lead, list(raw_argv[1:]))


def register_parser(
    subparsers: Any,
    skip_cmds: set[str] | frozenset[str] | None = None,
) -> None:
    """Register backward-compatible SmartScript alias subparsers."""
    skip = set(skip_cmds or ())
    choices = getattr(subparsers, "choices", None)
    existing = set(choices.keys()) if isinstance(choices, dict) else set()

    for alias in sorted(SMARTSCRIPT_CLI_ALIASES):
        if alias in skip or alias in existing:
            continue
        dest = f"{alias.replace('-', '_')}_args"
        canonical = _canonical_label(alias)
        parser = subparsers.add_parser(
            alias,
            add_help=False,
            help=f"Deprecated alias for `{canonical}`.",
        )
        parser.add_argument(dest, nargs=argparse.REMAINDER)
        parser.set_defaults(func=_make_alias_handler(alias, dest))


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "SMARTSCRIPT_CLI_ALIASES",
    "passthrough_dispatch",
    "register_parser",
)
