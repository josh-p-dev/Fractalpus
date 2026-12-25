"""Passthrough CLI cell extracted from scripts/fractalpus_cli.py."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import (
    _cli_attr,
    _import_fractalpus_module,
    _load_script_module,
    _normalize_exit_code,
)

PRIORITY = 50

_BUS_WATCH_PATH_FLAGS: frozenset[str] = frozenset({
    "--manifest", "--registry-json", "--shifts-dir", "--events-out",
    "--calibration-out", "--ops-dir", "--state-file", "--out",
})


def _dispatch_script_main(
    module_name: str,
    forwarded: list[str],
    *,
    prog_label: str,
    pass_argv: bool = True,
) -> int:
    """Shared passthrough helper for sibling CLI scripts."""
    load_mod = _cli_attr("_load_script_module", _load_script_module)
    mod = load_mod(module_name)
    main_fn = getattr(mod, "main", None) if mod is not None else None
    if not callable(main_fn):
        print(f"error: scripts/{module_name}.py is unavailable", file=sys.stderr)
        return 1
    prev_argv = sys.argv
    sys.argv = [prog_label, *forwarded]
    try:
        if pass_argv:
            return _normalize_exit_code(main_fn(forwarded))
        return _normalize_exit_code(main_fn())
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)
    finally:
        sys.argv = prev_argv


def _dispatch_module_main(module_main: Any, forwarded: list[str]) -> int:
    try:
        return _normalize_exit_code(module_main(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def _invoke_module_main_with_prog(
    module_obj: Any,
    main_fn: Any,
    forwarded: list[str],
    *,
    prog_label: str,
) -> int:
    """Invoke *main_fn(forwarded)* with normalized argparse ``prog`` label."""
    prev_argv = sys.argv
    patched: list[tuple[str, Any]] = []
    if module_obj is not None:
        for attr_name in ("build_parser", "_build_parser"):
            orig_builder = getattr(module_obj, attr_name, None)
            if not callable(orig_builder):
                continue

            def _wrapped_builder(
                *b_args: Any,
                _orig: Any = orig_builder,
                _prog: str = prog_label,
                **b_kwargs: Any,
            ) -> Any:
                built_parser = _orig(*b_args, **b_kwargs)
                if hasattr(built_parser, "prog"):
                    built_parser.prog = _prog
                return built_parser

            setattr(module_obj, attr_name, _wrapped_builder)
            patched.append((attr_name, orig_builder))
    sys.argv = [prog_label, *forwarded]
    try:
        return _normalize_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)
    finally:
        sys.argv = prev_argv
        for attr_name, orig_builder in patched:
            setattr(module_obj, attr_name, orig_builder)


def _dispatch_board(forwarded: list[str]) -> int:
    dispatch_script = _cli_attr("_dispatch_script_main", _dispatch_script_main)
    return dispatch_script("gh_board", forwarded, prog_label="fractalpus board", pass_argv=True)


def _normalize_bus_forwarded_args(
    forwarded: list[str],
    *,
    cwd: Path | None = None,
) -> tuple[list[str], Path | None]:
    """Harmonize `fractalpus bus` wrapper flags before forwarding to `org_bus`."""
    end_before_sep = forwarded.index("--") if "--" in forwarded else len(forwarded)
    before_sep = forwarded[:end_before_sep]
    after_sep = forwarded[end_before_sep:]
    subcmd = next((tok for tok in before_sep if not tok.startswith("-")), None)

    if subcmd == "launch-one":
        has_registry_json = any(
            tok == "--registry-json" or tok.startswith("--registry-json=")
            for tok in before_sep
        )
        normalized: list[str] = []
        i = 0
        while i < len(before_sep):
            tok = before_sep[i]
            if tok == "--registry-out":
                if has_registry_json:
                    i += 2 if i + 1 < len(before_sep) else 1
                    continue
                normalized.append("--registry-json")
                i += 1
                continue
            if tok.startswith("--registry-out="):
                if has_registry_json:
                    i += 1
                    continue
                normalized.append("--registry-json=" + tok[len("--registry-out="):])
                i += 1
                continue
            normalized.append(tok)
            i += 1
        return (normalized + after_sep, None)

    if subcmd == "watch":
        has_help = any(tok in ("-h", "--help") for tok in before_sep)
        repo_root: Path | None = None
        stripped: list[str] = []
        i = 0
        while i < len(before_sep):
            tok = before_sep[i]
            if tok == "--repo-root":
                if i + 1 >= len(before_sep) or (has_help and before_sep[i + 1] in ("-h", "--help")):
                    if not has_help:
                        raise ValueError("error: --repo-root requires a directory path")
                    i += 1
                    continue
                raw_val = before_sep[i + 1]
                if not raw_val.strip():
                    if not has_help:
                        raise ValueError("error: --repo-root requires a directory path")
                    i += 2
                    continue
                repo_root = Path(raw_val)
                i += 2
                continue
            if tok.startswith("--repo-root="):
                raw_val = tok[len("--repo-root="):]
                if not raw_val.strip():
                    if not has_help:
                        raise ValueError("error: --repo-root requires a directory path")
                    i += 1
                    continue
                repo_root = Path(raw_val)
                i += 1
                continue
            stripped.append(tok)
            i += 1

        if repo_root is None:
            return (stripped + after_sep, None)

        base_cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        resolved_args: list[str] = []
        j = 0
        while j < len(stripped):
            tok = stripped[j]
            if tok in _BUS_WATCH_PATH_FLAGS and j + 1 < len(stripped):
                resolved_args.append(tok)
                val = stripped[j + 1]
                if val and not Path(val).is_absolute():
                    val = str((base_cwd / val).resolve())
                resolved_args.append(val)
                j += 2
                continue
            flag, eq, val = tok.partition("=")
            if eq and flag in _BUS_WATCH_PATH_FLAGS:
                if val and not Path(val).is_absolute():
                    resolved_args.append(f"{flag}={(base_cwd / val).resolve()}")
                else:
                    resolved_args.append(tok)
                j += 1
                continue
            resolved_args.append(tok)
            j += 1
        return (resolved_args + after_sep, repo_root)

    return (list(forwarded), None)


def _dispatch_bus(forwarded: list[str]) -> int:
    norm_fn = _cli_attr("_normalize_bus_forwarded_args", _normalize_bus_forwarded_args)
    dispatch_script = _cli_attr("_dispatch_script_main", _dispatch_script_main)
    try:
        normalized, repo_root = norm_fn(forwarded, cwd=Path.cwd())
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if repo_root is not None:
        target_dir = repo_root.expanduser().resolve()
        if not target_dir.is_dir():
            print(f"error: --repo-root directory does not exist: {repo_root}", file=sys.stderr)
            return 2
        prev_cwd = Path.cwd()
        os.chdir(target_dir)
        try:
            return dispatch_script("org_bus", normalized, prog_label="fractalpus bus", pass_argv=False)
        finally:
            os.chdir(prev_cwd)
    return dispatch_script("org_bus", normalized, prog_label="fractalpus bus", pass_argv=False)


def _dispatch_train(forwarded: list[str]) -> int:
    import_mod = _cli_attr("_import_fractalpus_module", _import_fractalpus_module)
    dispatch_mod = _cli_attr("_dispatch_module_main", _dispatch_module_main)
    dispatch_script = _cli_attr("_dispatch_script_main", _dispatch_script_main)
    if forwarded and forwarded[0] == "autopilot":
        autopilot_main = import_mod("train_autopilot").main
        return dispatch_mod(autopilot_main, forwarded)
    if forwarded and forwarded[0] == "release":
        release_main = import_mod("release_train").main
        return dispatch_mod(release_main, forwarded[1:])
    return dispatch_script("merge_train", forwarded, prog_label="fractalpus train", pass_argv=True)


def _dispatch_graveyard(forwarded: list[str]) -> int:
    load_mod = _cli_attr("_load_script_module", _load_script_module)
    invoke_prog = _cli_attr("_invoke_module_main_with_prog", _invoke_module_main_with_prog)
    mod = load_mod("graveyard_graph")
    main_fn = getattr(mod, "main", None) if mod is not None else None
    if not callable(main_fn):
        print("error: scripts/graveyard_graph.py is unavailable", file=sys.stderr)
        return 1
    return invoke_prog(mod, main_fn, forwarded, prog_label="fractalpus graveyard")


def _dispatch_smartscripts(forwarded: list[str]) -> int:
    import_mod = _cli_attr("_import_fractalpus_module", _import_fractalpus_module)
    invoke_prog = _cli_attr("_invoke_module_main_with_prog", _invoke_module_main_with_prog)
    ss_mod = import_mod("smartscripts.__main__")
    return invoke_prog(ss_mod, ss_mod.main, forwarded, prog_label="fractalpus smartscripts")


def _dispatch_pheromones(forwarded: list[str]) -> int:
    import_mod = _cli_attr("_import_fractalpus_module", _import_fractalpus_module)
    dispatch_mod = _cli_attr("_dispatch_module_main", _dispatch_module_main)
    ph_main = import_mod("pheromones").main
    return dispatch_mod(ph_main, forwarded)


def _dispatch_race(forwarded: list[str]) -> int:
    dispatch_script = _cli_attr("_dispatch_script_main", _dispatch_script_main)
    return dispatch_script("speculative_race", forwarded, prog_label="fractalpus race", pass_argv=True)


def _dispatch_watch(forwarded: list[str]) -> int:
    load_mod = _cli_attr("_load_script_module", _load_script_module)
    mod = load_mod("jev_watch")
    main_fn = getattr(mod, "main", None) if mod is not None else None
    if not callable(main_fn):
        print(
            json.dumps({"ok": False, "error": "jev_watch is unavailable (scripts/jev_watch.py not found)"}),
            file=sys.stderr,
        )
        return 1
    try:
        return _normalize_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def _dispatch_crosscheck(forwarded: list[str]) -> int:
    load_mod = _cli_attr("_load_script_module", _load_script_module)
    mod = load_mod("behavioral_crosscheck")
    main_fn = getattr(mod, "main", None) if mod is not None else None
    if not callable(main_fn):
        print(
            json.dumps({
                "ok": False,
                "verdict": "inconclusive_env_error",
                "error": "behavioral_crosscheck is unavailable (scripts/behavioral_crosscheck.py not found)",
            }),
            file=sys.stderr,
        )
        return 3
    try:
        return _normalize_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def _dispatch_ci_local(forwarded: list[str]) -> int:
    from fractalpus.ci_local import main as ci_local_main

    try:
        return _normalize_exit_code(ci_local_main(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def _dispatch_exorcise(forwarded: list[str]) -> int:
    from fractalpus.exorcist import main as exorcist_main

    try:
        return _normalize_exit_code(exorcist_main(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def _dispatch_oss_shield(forwarded: list[str]) -> int:
    dispatch_script = _cli_attr("_dispatch_script_main", _dispatch_script_main)
    return dispatch_script(
        "oss_shield_check",
        forwarded,
        prog_label="fractalpus oss-shield",
        pass_argv=True,
    )


def _delegate_cli_cmd(cmd_name: str, arg_attr: str, argv: list[str]) -> int:
    fn = _cli_attr(cmd_name, None)
    if callable(fn):
        return _normalize_exit_code(fn(argparse.Namespace(**{arg_attr: argv})))
    print(f"error: {cmd_name} is unavailable", file=sys.stderr)
    return 1


_PASSTHROUGH_DISPATCH = {
    "bus": _dispatch_bus,
    "board": _dispatch_board,
    "train": _dispatch_train,
    "watch": _dispatch_watch,
    "crosscheck": _dispatch_crosscheck,
    "ci-local": _dispatch_ci_local,
    "exorcise": _dispatch_exorcise,
    "oss-shield": _dispatch_oss_shield,
    "shadow-rsi": lambda argv: _delegate_cli_cmd("cmd_shadow_rsi", "shadow_rsi_args", argv),
    "experiment-scientist": lambda argv: _delegate_cli_cmd("cmd_experiment_scientist", "experiment_scientist_args", argv),
    "topology": lambda argv: _delegate_cli_cmd("cmd_topology", "topology_args", argv),
    "causal-replay": lambda argv: _delegate_cli_cmd("cmd_causal_replay", "causal_replay_args", argv),
    "proof-verify": lambda argv: _delegate_cli_cmd("cmd_proof_verify", "proof_verify_args", argv),
    "autocurriculum": lambda argv: _delegate_cli_cmd("cmd_autocurriculum", "autocurriculum_args", argv),
    "stigmergy": lambda argv: _delegate_cli_cmd("cmd_stigmergy", "stigmergy_args", argv),
    "graveyard": _dispatch_graveyard,
    "smartscripts": _dispatch_smartscripts,
    "pheromones": _dispatch_pheromones,
    "race": _dispatch_race,
}


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    """Dispatch *raw_argv* via ``_PASSTHROUGH_DISPATCH`` when leading command matches."""
    if raw_argv and raw_argv[0] in _PASSTHROUGH_DISPATCH:
        return _normalize_exit_code(_PASSTHROUGH_DISPATCH[raw_argv[0]](raw_argv[1:]))
    return None


def cmd_bus(args: argparse.Namespace) -> int:
    return _cli_attr("_dispatch_bus", _dispatch_bus)(list(getattr(args, "bus_args", []) or []))


def cmd_board(args: argparse.Namespace) -> int:
    return _cli_attr("_dispatch_board", _dispatch_board)(list(getattr(args, "board_args", []) or []))


def cmd_train(args: argparse.Namespace) -> int:
    return _cli_attr("_dispatch_train", _dispatch_train)(list(getattr(args, "train_args", []) or []))


def cmd_watch(args: argparse.Namespace) -> int:
    return _cli_attr("_dispatch_watch", _dispatch_watch)(list(getattr(args, "watch_args", []) or []))


def cmd_ci_local(args: argparse.Namespace) -> int:
    return _cli_attr("_dispatch_ci_local", _dispatch_ci_local)(list(getattr(args, "ci_local_args", []) or []))


def cmd_oss_shield(args: argparse.Namespace) -> int:
    return _cli_attr("_dispatch_oss_shield", _dispatch_oss_shield)(list(getattr(args, "oss_shield_args", []) or []))


def cmd_crosscheck(args: argparse.Namespace) -> int:
    return _cli_attr("_dispatch_crosscheck", _dispatch_crosscheck)(list(getattr(args, "crosscheck_args", []) or []))


def cmd_graveyard(args: argparse.Namespace) -> int:
    return _cli_attr("_dispatch_graveyard", _dispatch_graveyard)(list(getattr(args, "graveyard_args", []) or []))


def cmd_smartscripts(args: argparse.Namespace) -> int:
    return _cli_attr("_dispatch_smartscripts", _dispatch_smartscripts)(list(getattr(args, "smartscripts_args", []) or []))


def cmd_pheromones(args: argparse.Namespace) -> int:
    return _cli_attr("_dispatch_pheromones", _dispatch_pheromones)(list(getattr(args, "pheromones_args", []) or []))


def cmd_race(args: argparse.Namespace) -> int:
    return _cli_attr("_dispatch_race", _dispatch_race)(list(getattr(args, "race_args", []) or []))


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    """Register passthrough subcommands on *subparsers*."""
    skip = set(skip_cmds or ())

    p_ci = subparsers.add_parser("ci-local", help="Run local CI checks.")
    p_ci.add_argument("ci_local_args", nargs=argparse.REMAINDER, help="Arguments forwarded to fractalpus.ci_local.")
    p_ci.set_defaults(func=cmd_ci_local)

    p_oss = subparsers.add_parser("oss-shield", help="Run OSS leakage shield check.")
    p_oss.add_argument("oss_shield_args", nargs=argparse.REMAINDER, help="Arguments forwarded to oss_shield_check.")
    p_oss.set_defaults(func=cmd_oss_shield)

    specs = (
        ("bus", "bus_args", cmd_bus, "Forward commands verbatim to org_bus.", True),
        ("board", "board_args", cmd_board, "Forward commands verbatim to gh_board.", True),
        ("train", "train_args", cmd_train, "Forward commands verbatim to merge_train.", False),
        ("watch", "watch_args", cmd_watch, "Forward commands verbatim to jev_watch.", False),
        ("crosscheck", "crosscheck_args", cmd_crosscheck, "Forward commands verbatim to behavioral_crosscheck.", False),
        ("graveyard", "graveyard_args", cmd_graveyard, "Forward commands to scripts/graveyard_graph.py.", False),
        ("smartscripts", "smartscripts_args", cmd_smartscripts, "Forward commands to fractalpus.smartscripts.__main__.", True),
        ("pheromones", "pheromones_args", cmd_pheromones, "Forward commands to fractalpus.pheromones.", False),
        ("race", "race_args", cmd_race, "Forward commands to scripts/speculative_race.py.", False),
    )
    for name, dest, fn, help_text, skippable in specs:
        if skippable and name in skip:
            continue
        p = subparsers.add_parser(name, add_help=False, help=help_text)
        p.add_argument(dest, nargs=argparse.REMAINDER)
        p.set_defaults(func=fn)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "_BUS_WATCH_PATH_FLAGS", "_dispatch_script_main", "_dispatch_module_main",
    "_invoke_module_main_with_prog", "_dispatch_board", "_normalize_bus_forwarded_args",
    "_dispatch_bus", "_dispatch_train", "_dispatch_graveyard", "_dispatch_smartscripts",
    "_dispatch_pheromones", "_dispatch_race", "_dispatch_watch", "_dispatch_crosscheck",
    "_dispatch_ci_local", "_dispatch_exorcise", "_dispatch_oss_shield",
    "_PASSTHROUGH_DISPATCH", "passthrough_dispatch", "cmd_bus", "cmd_board",
    "cmd_train", "cmd_watch", "cmd_ci_local", "cmd_oss_shield", "cmd_crosscheck",
    "cmd_graveyard", "cmd_smartscripts", "cmd_pheromones", "cmd_race",
)
