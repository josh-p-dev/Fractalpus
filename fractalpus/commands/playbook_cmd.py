"""Cellular CLI command: ``fractalpus playbook``.

Manages the generated capability playbook (``sync`` / ``status``) and the
one-time API keys onboarding nudge state (``dismiss-keys-nudge`` /
``reset-keys-nudge``), emitting fail-open DecisionContractV1 /
DecisionEffectV1 telemetry to the capability ledger.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
from pathlib import Path
import sys
from types import ModuleType
from typing import Any
import uuid

from fractalpus.commands import CommandSpec

_PRODUCER_ID = "fractalpus.commands.playbook"


def _resolve_repo_root(raw: str | None) -> Path:
    if raw:
        return Path(raw).expanduser().resolve()
    return Path.cwd().resolve()


def _resolve_optional_path(raw: str | None) -> Path | None:
    if not raw:
        return None
    return Path(raw).expanduser().resolve()


def _load_keys_nudge_cell(repo_root: Path | None = None) -> ModuleType:
    """Load ``hooks/session_start_cells/keys_nudge_cell.py`` robustly.

    Checks the repo checkout relative to ``repo_root`` and ``__file__`` via
    ``importlib.util.spec_from_file_location``, falling back to a standard
    package import so the command works in both git checkouts and installed
    wheels.
    """
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(
            Path(repo_root) / "hooks" / "session_start_cells" / "keys_nudge_cell.py"
        )
    repo_from_file = Path(__file__).resolve().parents[2]
    file_candidate = (
        repo_from_file / "hooks" / "session_start_cells" / "keys_nudge_cell.py"
    )
    if file_candidate not in candidates:
        candidates.append(file_candidate)

    for candidate in candidates:
        if candidate.is_file():
            module_name = "_fractalpus_keys_nudge_cell"
            existing = sys.modules.get(module_name)
            if existing is not None:
                return existing
            spec = importlib.util.spec_from_file_location(module_name, candidate)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = mod
                spec.loader.exec_module(mod)
                return mod

    return importlib.import_module("hooks.session_start_cells.keys_nudge_cell")


def _build_decision_telemetry(
    *,
    consumer_id: str,
    activation_mechanism: str,
    changed: bool,
    before: Any,
    after: Any,
    effective: bool = True,
    dry_run: bool = False,
    receipt_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    rid = receipt_id or f"playbook-{uuid.uuid4().hex[:12]}"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _PRODUCER_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _PRODUCER_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "dry_run" if dry_run else "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": before,
            "after": after,
            "receipt_id": rid,
        },
    }
    return contract, effect


def _emit_decision_telemetry(
    *,
    action: str,
    contract: dict[str, Any],
    effect: dict[str, Any],
    repo_root: Path,
    effective: bool = True,
    dry_run: bool = False,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Fail-open DecisionContractV1 + DecisionEffectV1 ledger emitter."""
    if dry_run:
        return None
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    eff_ops = Path(env_ops) if env_ops else (Path(repo_root) / ".ops")
    try:
        eff_ops.mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001
        if not eff_ops.is_dir():
            return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:  # noqa: BLE001
        return None
    try:
        return record_organ_activation(
            _PRODUCER_ID,
            phase=f"playbook:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001
        return None


def _cmd_sync(args: argparse.Namespace) -> int:
    from fractalpus.onboarding_cells import (
        capability_playbook_status,
        sync_capability_playbook,
    )

    repo_root = _resolve_repo_root(getattr(args, "repo_root", None))
    force = bool(getattr(args, "force", False))
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))

    before_status = capability_playbook_status(repo_root)
    result = sync_capability_playbook(repo_root, force=force, dry_run=dry_run)

    changed = bool(result.get("changed", False))
    written = bool(result.get("written", False))
    effective = bool(written or result.get("in_sync", False)) and not dry_run

    contract, effect = _build_decision_telemetry(
        consumer_id="fractalpus.onboarding_cells.capability_playbook",
        activation_mechanism="cli:fractalpus playbook sync",
        changed=changed,
        before={
            "exists": bool(before_status.get("exists", False)),
            "in_sync": bool(before_status.get("in_sync", False)),
            "sha256": before_status.get("existing_sha256"),
        },
        after={
            "written": written,
            "in_sync": bool(result.get("in_sync", False)),
            "sha256": result.get("sha256"),
            "command_count": result.get("command_count"),
        },
        effective=effective,
        dry_run=dry_run,
    )
    _emit_decision_telemetry(
        action="sync",
        contract=contract,
        effect=effect,
        repo_root=repo_root,
        effective=effective,
        dry_run=dry_run,
        detail={
            "relative_path": result.get("relative_path"),
            "force": force,
            "dry_run": dry_run,
            "written": written,
            "changed": changed,
        },
    )

    payload: dict[str, Any] = {
        "command": "sync",
        "repo_root": str(repo_root),
        **result,
        "decision_contract": contract,
        "decision_effect": effect,
    }

    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        rel = result.get("relative_path", "PLAYBOOK.md")
        cmd_count = result.get("command_count", 0)
        size = result.get("bytes", 0)
        if dry_run:
            state_label = "would update" if changed else "already in sync (dry-run)"
        elif written:
            state_label = "updated"
        else:
            state_label = "already in sync"
        print(
            f"Playbook {state_label}: {rel} "
            f"({cmd_count} commands, {size} bytes)"
        )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    from fractalpus.onboarding_cells import capability_playbook_status

    repo_root = _resolve_repo_root(getattr(args, "repo_root", None))
    config_path = _resolve_optional_path(getattr(args, "config_path", None))
    secrets_path = _resolve_optional_path(getattr(args, "secrets_path", None))
    as_json = bool(getattr(args, "json", False))

    playbook_status = capability_playbook_status(repo_root)
    nudge_mod = _load_keys_nudge_cell(repo_root)
    keys_configured = nudge_mod.detect_configured_keys(
        repo_root=repo_root,
        secrets_path=secrets_path,
    )
    nudge_state = nudge_mod.get_keys_nudge_state(config_path=config_path)

    status_snapshot = {
        "playbook_exists": bool(playbook_status.get("exists", False)),
        "playbook_in_sync": bool(playbook_status.get("in_sync", False)),
        "keys_nudge_state": nudge_state,
        "keys_configured": keys_configured,
    }
    contract, effect = _build_decision_telemetry(
        consumer_id="fractalpus.onboarding_cells.capability_playbook",
        activation_mechanism="cli:fractalpus playbook status",
        changed=False,
        before=status_snapshot,
        after=status_snapshot,
        effective=True,
        dry_run=False,
    )
    _emit_decision_telemetry(
        action="status",
        contract=contract,
        effect=effect,
        repo_root=repo_root,
        effective=True,
        dry_run=False,
        detail={
            "in_sync": bool(playbook_status.get("in_sync", False)),
            "stale": bool(playbook_status.get("stale", False)),
            "keys_nudge_state": nudge_state,
        },
    )

    payload: dict[str, Any] = {
        "command": "status",
        "repo_root": str(repo_root),
        "playbook": playbook_status,
        "keys": {
            "configured": keys_configured,
            "nudge_state": nudge_state,
        },
        "decision_contract": contract,
        "decision_effect": effect,
    }

    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        rel = playbook_status.get("relative_path", "PLAYBOOK.md")
        exists = bool(playbook_status.get("exists", False))
        in_sync = bool(playbook_status.get("in_sync", False))
        stale = bool(playbook_status.get("stale", False))
        cmd_count = playbook_status.get("command_count", 0)
        if not exists:
            pb_state = "missing"
        elif in_sync:
            pb_state = "in sync"
        elif stale:
            pb_state = "stale"
        else:
            pb_state = "out of sync"
        openrouter_ok = "configured" if keys_configured.get("openrouter") else "missing"
        jev_ok = "configured" if keys_configured.get("jev") else "missing"
        nudge_label = nudge_state or "pending"
        print(f"Playbook: {rel} [{pb_state}] ({cmd_count} commands)")
        print(
            f"API Keys: OPENROUTER_API_KEY={openrouter_ok}, "
            f"JEV_API_KEY={jev_ok}"
        )
        print(f"Keys Nudge State: {nudge_label}")
    return 0


def _cmd_set_nudge(args: argparse.Namespace, *, target_state: str | None, action: str) -> int:
    repo_root = _resolve_repo_root(getattr(args, "repo_root", None))
    config_path = _resolve_optional_path(getattr(args, "config_path", None))
    as_json = bool(getattr(args, "json", False))

    nudge_mod = _load_keys_nudge_cell(repo_root)
    before_state = nudge_mod.get_keys_nudge_state(config_path=config_path)
    resolved_target = (
        nudge_mod.NUDGE_STATE_DECLINED if target_state == "declined" else target_state
    )
    update_result = nudge_mod.set_keys_nudge_state(
        resolved_target,
        config_path=config_path,
    )
    after_state = (
        update_result.get("state", resolved_target)
        if isinstance(update_result, dict)
        else resolved_target
    )
    changed = before_state != after_state

    contract, effect = _build_decision_telemetry(
        consumer_id="hooks.session_start_cells.keys_nudge_cell",
        activation_mechanism=f"cli:fractalpus playbook {action}",
        changed=changed,
        before=before_state,
        after=after_state,
        effective=True,
        dry_run=False,
    )
    _emit_decision_telemetry(
        action=action,
        contract=contract,
        effect=effect,
        repo_root=repo_root,
        effective=True,
        dry_run=False,
        detail={
            "before_state": before_state,
            "after_state": after_state,
            "changed": changed,
        },
    )

    payload: dict[str, Any] = {
        "command": action,
        "repo_root": str(repo_root),
        "before_state": before_state,
        "after_state": after_state,
        "changed": changed,
        "result": update_result,
        "decision_contract": contract,
        "decision_effect": effect,
    }

    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        if action == "dismiss-keys-nudge":
            print(
                f"Keys onboarding nudge dismissed "
                f"({before_state or 'pending'} -> {after_state or 'declined'})."
            )
        else:
            print(
                f"Keys onboarding nudge reset "
                f"({before_state or 'pending'} -> {after_state or 'pending'})."
            )
    return 0


def cmd_playbook(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "playbook_cmd", None) or "status"
    if subcmd == "sync":
        return _cmd_sync(args)
    if subcmd == "status":
        return _cmd_status(args)
    if subcmd == "dismiss-keys-nudge":
        return _cmd_set_nudge(args, target_state="declined", action="dismiss-keys-nudge")
    if subcmd == "reset-keys-nudge":
        return _cmd_set_nudge(args, target_state=None, action="reset-keys-nudge")
    raise ValueError(f"Unknown playbook subcommand: {subcmd!r}")


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_playbook = subparsers.add_parser(
        "playbook",
        help="Manage the generated capability playbook and keys onboarding nudge.",
    )
    p_playbook.set_defaults(func=cmd_playbook, playbook_cmd="status")
    sub = p_playbook.add_subparsers(dest="playbook_cmd")

    p_sync = sub.add_parser(
        "sync",
        help="Generate or update the repository capability playbook.",
    )
    p_sync.add_argument("--repo-root", default=None, help="Repository root directory.")
    p_sync.add_argument(
        "--force",
        action="store_true",
        help="Rewrite playbook even if already in sync.",
    )
    p_sync.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview playbook changes without writing files or ledger events.",
    )
    p_sync.add_argument("--json", action="store_true", help="Emit single JSON object.")
    p_sync.set_defaults(func=cmd_playbook, playbook_cmd="sync")

    p_status = sub.add_parser(
        "status",
        help="Show capability playbook sync status and API keys nudge state.",
    )
    p_status.add_argument("--repo-root", default=None, help="Repository root directory.")
    p_status.add_argument(
        "--config-path",
        default=None,
        help="Override global Fractalpus config.json path.",
    )
    p_status.add_argument(
        "--secrets-path",
        default=None,
        help="Override global Fractalpus secrets.json path.",
    )
    p_status.add_argument("--json", action="store_true", help="Emit single JSON object.")
    p_status.set_defaults(func=cmd_playbook, playbook_cmd="status")

    p_dismiss = sub.add_parser(
        "dismiss-keys-nudge",
        help="Permanently silence the one-time API keys onboarding nudge.",
    )
    p_dismiss.add_argument("--repo-root", default=None, help="Repository root directory.")
    p_dismiss.add_argument(
        "--config-path",
        default=None,
        help="Override global Fractalpus config.json path.",
    )
    p_dismiss.add_argument("--json", action="store_true", help="Emit single JSON object.")
    p_dismiss.set_defaults(func=cmd_playbook, playbook_cmd="dismiss-keys-nudge")

    p_reset = sub.add_parser(
        "reset-keys-nudge",
        help="Reset the API keys onboarding nudge state back to pending.",
    )
    p_reset.add_argument("--repo-root", default=None, help="Repository root directory.")
    p_reset.add_argument(
        "--config-path",
        default=None,
        help="Override global Fractalpus config.json path.",
    )
    p_reset.add_argument("--json", action="store_true", help="Emit single JSON object.")
    p_reset.set_defaults(func=cmd_playbook, playbook_cmd="reset-keys-nudge")

    return p_playbook


COMMAND_SPEC = CommandSpec(
    name="playbook",
    help="Manage the generated capability playbook and keys onboarding nudge.",
    register_parser=register_parser,
    handler=cmd_playbook,
    group="onboarding",
)
