"""Cellular CLI command: ``fractalpus consent-onboarding``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.onboarding.consent_discovery import (
    CONSENT_STATES,
    ORGAN_IDS,
    discover_organs,
    evaluate_session_start_consent,
    record_consent_decision,
)


def cmd_consent_onboarding(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "consent_onboarding_cmd", None) or "prompt"
    repo_root = Path(getattr(args, "repo_root", None) or ".").resolve()
    harness = str(getattr(args, "harness", None) or "antigravity")
    user_config = getattr(args, "user_config", None)
    as_json = bool(getattr(args, "json", False))

    if subcmd == "status":
        statuses = discover_organs(
            repo_root,
            harness=harness,
            user_config_path=user_config,
        )
        if as_json:
            print(json.dumps([s.to_dict() for s in statuses], indent=2, sort_keys=True))
        else:
            for item in statuses:
                print(
                    f"{item.organ_id}: configured={item.configured} "
                    f"eligible={item.eligible} consent={item.consent_state} ({item.reason})"
                )
        return 0

    if subcmd == "prompt":
        payload = evaluate_session_start_consent(
            repo_root,
            harness=harness,
            user_config_path=user_config,
        )
        if as_json:
            print(json.dumps(payload.to_dict(), indent=2, sort_keys=True))
        elif payload.should_prompt:
            print(payload.prompt_text)
        return 0

    if subcmd == "record":
        organ_id = str(getattr(args, "organ"))
        state = str(getattr(args, "state"))
        decision = record_consent_decision(
            organ_id,
            state,
            user_config_path=user_config,
            harness=harness,
            repo_root=repo_root,
        )
        try:
            from fractalpus.onboarding_cells.auto_consent_flow import (
                clear_marker_if_all_decided,
            )

            clear_marker_if_all_decided(
                repo_root,
                user_config_path=user_config,
                harness=harness,
            )
        except Exception:  # noqa: BLE001
            pass
        print(json.dumps({"organ_id": decision.organ_id, **decision.to_dict()}, indent=2, sort_keys=True))
        return 0

    if subcmd == "unlock-all":
        from fractalpus.onboarding_cells.auto_consent_flow import unlock_all_organs

        if getattr(args, "no_auto_upgrade", False):
            enable_au: bool | None = False
        elif getattr(args, "enable_auto_upgrade", False):
            enable_au = True
        else:
            enable_au = None
        try:
            res = unlock_all_organs(
                repo_root,
                enable_auto_upgrade=enable_au,
                harness=harness,
                user_config_path=user_config,
            )
        except (ValueError, OSError) as exc:
            print(
                json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True)
            )
            return 2
        if isinstance(res, dict) and "status" not in res:
            res = {
                **res,
                "status": "unlocked"
                if res.get("granted") or res.get("activated_local_organs")
                else "already_unlocked",
            }
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0

    print(
        json.dumps(
            {"ok": False, "error": "UNKNOWN_SUBCOMMAND", "supported": ["status", "prompt", "record", "unlock-all"]},
            indent=2,
            sort_keys=True,
        )
    )
    return 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "consent-onboarding",
        help="Universal consent-first disabled-organ discovery and decision store.",
    )
    sub = p_root.add_subparsers(dest="consent_onboarding_cmd")

    for name, help_text in (
        ("status", "Show configuration, eligibility, and consent status for all discoverable organs."),
        ("prompt", "Evaluate SessionStart consent discovery and emit ConsentPromptPayloadV1."),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--repo-root", dest="repo_root", default=".", help="Target repository root.")
        p.add_argument("--harness", default="antigravity", help="Harness name (antigravity|codex|claude_code).")
        p.add_argument("--user-config", dest="user_config", default=None, help="Override user config JSON path.")
        p.add_argument("--json", action="store_true", help="Emit JSON output.")
        p.set_defaults(func=cmd_consent_onboarding)

    p_rec = sub.add_parser(
        "record",
        help="Atomically persist a per-organ consent decision in user config.",
    )
    p_rec.add_argument("--organ", required=True, choices=ORGAN_IDS, help="Organ identifier.")
    p_rec.add_argument("--state", required=True, choices=sorted(CONSENT_STATES), help="Consent state.")
    p_rec.add_argument("--repo-root", dest="repo_root", default=None, help="Optional repo root write-guard.")
    p_rec.add_argument("--harness", default="antigravity", help="Harness name (antigravity|codex|claude_code).")
    p_rec.add_argument("--user-config", dest="user_config", default=None, help="Override user config JSON path.")
    p_rec.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_rec.set_defaults(func=cmd_consent_onboarding)

    p_unlock = sub.add_parser(
        "unlock-all",
        help="Grant all currently unasked consent organs, preserving already-decided auto_upgrade settings unless explicitly overridden, and clear pending onboarding marker.",
    )
    p_unlock.add_argument("--repo-root", dest="repo_root", default=".", help="Target repository root.")
    p_unlock.add_argument("--harness", default="antigravity", help="Harness name (antigravity|codex|claude_code).")
    p_unlock.add_argument("--user-config", dest="user_config", default=None, help="Override user config JSON path.")
    p_unlock.add_argument("--no-auto-upgrade", dest="no_auto_upgrade", action="store_true", default=False, help="Do not enable auto_upgrade when unlocking all organs.")
    p_unlock.add_argument("--enable-auto-upgrade", dest="enable_auto_upgrade", action="store_true", default=False, help="Explicitly enable auto_upgrade even if previously declined.")
    p_unlock.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_unlock.set_defaults(func=cmd_consent_onboarding)

    p_root.set_defaults(func=cmd_consent_onboarding)
    return p_root


COMMAND_SPEC = CommandSpec(
    name="consent-onboarding",
    help="Universal consent-first disabled-organ discovery and decision store.",
    register_parser=register_parser,
    handler=cmd_consent_onboarding,
    group="ops",
)
