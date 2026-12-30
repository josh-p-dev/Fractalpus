"""Drop-in CLI command cell: ``fractalpus gh-skill-compile``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
Wires ``fractalpus.ghost_hands.skill_pack_compiler`` into a live CLI entrypoint
with subcommands: ``compile``, ``verify``, ``publish``, and ``inspect``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.skill_pack_compiler import (
    DEFAULT_SIGNING_KEY,
    SkillPackCompileError,
    SkillPackPurityError,
    compile_skill_pack,
    inspect_skill_pack,
    load_skill_pack,
    publish_skill_pack,
    verify_skill_pack,
)


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-skill-compile",
        help="Compile, verify, publish, and inspect signed Ghost Hands vision-motor skill packs.",
    )
    action_sub = parser.add_subparsers(dest="skill_action", required=True)

    p_compile = action_sub.add_parser("compile", help="Compile a verified hardware-input trajectory into a signed skill pack.")
    p_compile.add_argument("--input", required=True, help="Path to trajectory JSON file.")
    p_compile.add_argument("--output", required=True, help="Path to write compiled skill pack JSON.")
    p_compile.add_argument("--pack-id", default=None, help="Optional explicit pack ID.")
    p_compile.add_argument("--name", default=None, help="Optional explicit skill name.")
    p_compile.add_argument("--target-app", default=None, help="Optional target application name.")
    p_compile.add_argument("--signing-key", default=DEFAULT_SIGNING_KEY, help="HMAC-SHA256 signing key.")
    p_compile.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    p_compile.set_defaults(func=cmd_gh_skill_compile)

    p_verify = action_sub.add_parser("verify", help="Verify digest, signature, deopt_policy, and Canon Law 1 purity.")
    p_verify.add_argument("--pack", required=True, help="Path to compiled skill pack JSON or pack directory.")
    p_verify.add_argument("--signing-key", default=DEFAULT_SIGNING_KEY, help="HMAC-SHA256 signing key.")
    p_verify.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    p_verify.set_defaults(func=cmd_gh_skill_compile)

    p_publish = action_sub.add_parser("publish", help="Verify and publish a compiled skill pack to a depot directory.")
    p_publish.add_argument("--pack", required=True, help="Path to compiled skill pack JSON or pack directory.")
    p_publish.add_argument("--depot", required=True, help="Path to local/cross-repo pack depot directory.")
    p_publish.add_argument("--signing-key", default=DEFAULT_SIGNING_KEY, help="HMAC-SHA256 signing key.")
    p_publish.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    p_publish.set_defaults(func=cmd_gh_skill_compile)

    p_inspect = action_sub.add_parser("inspect", help="Inspect a compiled or published skill pack.")
    p_inspect.add_argument("--pack", required=True, help="Path to compiled skill pack JSON or pack directory.")
    p_inspect.add_argument("--signing-key", default=DEFAULT_SIGNING_KEY, help="HMAC-SHA256 signing key.")
    p_inspect.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    p_inspect.set_defaults(func=cmd_gh_skill_compile)

    parser.set_defaults(func=cmd_gh_skill_compile)
    return parser


def _emit(payload: dict[str, Any], *, as_json: bool, ok: bool, summary: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif ok:
        print(summary)
    else:
        print(summary, file=sys.stderr)


def cmd_gh_skill_compile(args: argparse.Namespace) -> int:
    action = getattr(args, "skill_action", None)
    as_json = bool(getattr(args, "json", False))
    signing_key = str(getattr(args, "signing_key", DEFAULT_SIGNING_KEY))

    try:
        if action == "compile":
            input_path = Path(args.input).expanduser()
            try:
                trajectory = json.loads(input_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise SkillPackCompileError(
                    f"failed to read trajectory '{input_path}': {exc}",
                    violations=("MALFORMED_TRAJECTORY",),
                    exit_code=1,
                ) from exc

            pack = compile_skill_pack(
                trajectory,
                pack_id=args.pack_id,
                name=args.name,
                target_app=args.target_app,
                signing_key=signing_key,
            )
            out_path = Path(args.output).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(pack, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            cert = pack["certificate"]
            payload = {
                "ok": True,
                "exit_code": 0,
                "pack_id": pack["pack_id"],
                "output_path": str(out_path),
                "manifest_digest_sha256": cert["manifest_digest_sha256"],
                "calls_ssdepot": cert["calls_ssdepot"],
                "fallback_mode": cert["fallback_mode"],
            }
            _emit(
                payload,
                as_json=as_json,
                ok=True,
                summary=f"OK compiled pack_id={pack['pack_id']} output={out_path}",
            )
            return 0

        if action == "verify":
            pack = load_skill_pack(Path(args.pack).expanduser())
            result = verify_skill_pack(pack, signing_key=signing_key)
            _emit(
                result.to_dict(),
                as_json=as_json,
                ok=result.ok,
                summary=(
                    f"OK verified pack_id={result.pack_id}"
                    if result.ok
                    else f"FAIL (exit {result.exit_code}) violations={','.join(result.violations)}: {'; '.join(result.reasons)}"
                ),
            )
            return result.exit_code

        if action == "publish":
            pack = load_skill_pack(Path(args.pack).expanduser())
            result = publish_skill_pack(
                pack,
                Path(args.depot).expanduser(),
                signing_key=signing_key,
            )
            _emit(
                result.to_dict(),
                as_json=as_json,
                ok=True,
                summary=f"OK published pack_id={result.pack_id} path={result.pack_path}",
            )
            return 0

        if action == "inspect":
            report = inspect_skill_pack(Path(args.pack).expanduser(), signing_key=signing_key)
            ok = bool(report["verification"]["ok"])
            exit_code = int(report["verification"]["exit_code"])
            _emit(
                report,
                as_json=as_json,
                ok=ok,
                summary=(
                    f"OK pack_id={report['pack_id']} steps={report['step_count']} verified={ok}"
                    if ok
                    else f"FAIL (exit {exit_code}) pack_id={report['pack_id']} verified=False"
                ),
            )
            return exit_code

        raise SkillPackCompileError(f"unknown action: {action}", violations=("UNKNOWN_ACTION",), exit_code=1)

    except SkillPackPurityError as exc:
        payload = {
            "ok": False,
            "exit_code": INPUT_PURITY_EXIT_CODE,
            "violations": list(exc.verdict.violations),
            "reason": exc.verdict.reason,
        }
        _emit(
            payload,
            as_json=as_json,
            ok=False,
            summary=f"FAIL (exit {INPUT_PURITY_EXIT_CODE}) purity violation: {exc.verdict.reason}",
        )
        return INPUT_PURITY_EXIT_CODE
    except SkillPackCompileError as exc:
        payload = {
            "ok": False,
            "exit_code": exc.exit_code,
            "violations": list(exc.violations),
            "reason": str(exc),
        }
        _emit(
            payload,
            as_json=as_json,
            ok=False,
            summary=f"FAIL (exit {exc.exit_code}): {exc}",
        )
        return exc.exit_code


COMMAND_SPEC = CommandSpec(
    name="gh-skill-compile",
    help="Compile, verify, publish, and inspect signed Ghost Hands vision-motor skill packs.",
    register_parser=register_parser,
    handler=cmd_gh_skill_compile,
    group="ghost-hands",
)
