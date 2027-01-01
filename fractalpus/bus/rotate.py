"""Atomic shift rotation helper for ``fractalpus bus rotate`` and ``rotate-shift``.

Orchestrates the canonical non-destructive shift rotation sequence:
  1. ``launch-one``: launch successor coordinator (or reuse explicit ``--new-cid``).
  2. ``rebind``: rebind active child conversations from ``from_cid`` to ``new_cid``.
  3. ``retire``: retire ``from_cid`` with ``--no-recursive`` (default) and ``--archive``.

Supports ``--dry-run`` for zero-side-effect validation and testing.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from typing import Any

from fractalpus.bus import resolve_org_bus

VALID_ATOMIC_TRIGGERS: frozenset[str] = frozenset({"yellow", "red", "phase_boundary", "manual"})


def _load_predecessor_issue_binding(
    from_cid: str,
    shifts_dir: str = "",
    repo_root: str = "",
) -> tuple[int | str | None, int | str | None]:
    """Read ``(epic_issue, ticket_issue)`` from the predecessor shift card."""
    import pathlib

    cleaned_from = str(from_cid or "").strip()
    if not cleaned_from:
        return None, None

    candidate_dirs: list[pathlib.Path] = []
    if str(shifts_dir or "").strip():
        candidate_dirs.append(pathlib.Path(shifts_dir).resolve())
    if str(repo_root or "").strip():
        candidate_dirs.append(pathlib.Path(repo_root).resolve() / ".ops" / "shifts")
    if not candidate_dirs:
        candidate_dirs.append(pathlib.Path.cwd().resolve() / ".ops" / "shifts")

    seen_files: set[pathlib.Path] = set()
    for base_dir in candidate_dirs:
        for subdir in (base_dir / "active", base_dir):
            if not subdir.is_dir():
                continue
            try:
                json_files = sorted(subdir.glob("*.json"))
            except OSError:
                continue
            for path in json_files:
                if path in seen_files or not path.is_file():
                    continue
                seen_files.add(path)
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                card_cid = str(data.get("conversation_id") or data.get("cid") or "").strip()
                if card_cid != cleaned_from:
                    continue
                epic = data.get("epic_issue")
                ticket = data.get("ticket_issue")
                if epic is not None or ticket is not None:
                    return epic, ticket
    return None, None


def _resolve_effective_issue_binding(
    *,
    from_cid: str,
    shifts_dir: str,
    repo_root: str,
    epic_issue: int | str | None,
    ticket_issue: int | str | None,
    no_gh_issue: bool,
) -> tuple[int | str | None, int | str | None]:
    """Resolve effective ``(epic_issue, ticket_issue)`` with predecessor inheritance."""
    if no_gh_issue:
        return None, None
    eff_epic = epic_issue
    eff_ticket = ticket_issue
    if eff_epic is None or eff_ticket is None:
        pred_epic, pred_ticket = _load_predecessor_issue_binding(
            from_cid,
            shifts_dir=shifts_dir,
            repo_root=repo_root,
        )
        if eff_epic is None:
            eff_epic = pred_epic
        if eff_ticket is None:
            eff_ticket = pred_ticket
    return eff_epic, eff_ticket


def _default_launch_successor(
    *,
    ob: Any,
    level: str,
    role: str,
    slot: str,
    title: str,
    brief_file: str,
    brief: str,
    model: str,
    repo_root: str,
    shifts_dir: str,
    from_cid: str,
    project_id: str = "",
    tags: str = "",
    epic_issue: int | str | None = None,
    ticket_issue: int | str | None = None,
    no_gh_issue: bool = False,
) -> dict[str, Any]:
    """Launch a successor conversation via ``org_bus.cmd_launch_one`` using the canonical parser."""
    import io
    import tempfile
    from contextlib import nullcontext, redirect_stdout

    from fractalpus.bus.launch_cells.cli import register_launch_commands

    eff_slot = slot.strip() or f"{level.lower()}-rotated"
    eff_title = title.strip() or f"[{level}] Rotated successor of {from_cid[:8]}"
    eff_level = str(level or "L0").strip() or "L0"

    parser = argparse.ArgumentParser(allow_abbrev=False)
    subparsers = parser.add_subparsers(dest="_cmd")
    register_launch_commands(subparsers, org_bus_mod=ob)

    tmp_ctx: Any = nullcontext(None)
    eff_brief_file = str(brief_file or "").strip()
    if not eff_brief_file and str(brief or "").strip():
        tmp_ctx = tempfile.TemporaryDirectory(prefix="fractalpus_rotate_brief_")

    with tmp_ctx as tmp_dir:
        if tmp_dir is not None:
            import pathlib

            bp = pathlib.Path(tmp_dir) / "rotate_brief.md"
            bp.write_text(str(brief), encoding="utf-8")
            eff_brief_file = str(bp)

        argv = [
            "launch-one",
            "--level",
            eff_level,
            "--slot",
            eff_slot,
            "--title",
            eff_title,
        ]
        if str(role or "").strip():
            argv.extend(["--role", str(role).strip()])
        if eff_brief_file:
            argv.extend(["--brief-file", eff_brief_file])
        if str(model or "").strip():
            argv.extend(["--model", str(model).strip()])
        if str(repo_root or "").strip():
            argv.extend(["--repo-root", str(repo_root).strip()])
        if str(shifts_dir or "").strip():
            argv.extend(["--shifts-dir", str(shifts_dir).strip()])
        if str(project_id or "").strip():
            argv.extend(["--project-id", str(project_id).strip()])
        if str(tags or "").strip():
            argv.extend(["--tags", str(tags).strip()])
        if no_gh_issue:
            argv.append("--no-gh-issue")
        else:
            if epic_issue is not None and str(epic_issue).strip() != "":
                argv.extend(["--epic", str(epic_issue).strip()])
            if ticket_issue is not None and str(ticket_issue).strip() != "":
                argv.extend(["--issue", str(ticket_issue).strip()])
        if eff_level.upper() == "L0":
            argv.append("--allow-l0-model")

        ns = parser.parse_args(argv)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = int(ob.cmd_launch_one(ns) or 0)
    raw = buf.getvalue().strip()
    parsed: dict[str, Any] = {}
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = {"raw_output": raw}
    cid = str(parsed.get("conversation_id") or parsed.get("cid") or "").strip()
    return {
        "ok": rc == 0 and bool(cid),
        "rc": rc,
        "conversation_id": cid,
        "slot": eff_slot,
        "title": eff_title,
        "detail": parsed,
    }


def _default_retire_old(
    *,
    from_cid: str,
    archive: bool,
    recursive: bool,
    prefix: str,
    shifts_dir: str,
    repo_root: str,
    dry_run: bool,
) -> dict[str, Any]:
    """Retire the outgoing coordinator CID non-recursively by default."""
    import io
    from contextlib import redirect_stdout

    from fractalpus.bus.retire import cmd_retire

    ns = argparse.Namespace(
        conversation_id=from_cid,
        archive=archive,
        recursive=recursive,
        no_reap_orphans=True,
        no_worktree_cleanup=True,
        prefix=prefix,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        dry_run=dry_run,
        slot="",
        manifest="",
        all_completed=False,
        ops_dir="",
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = int(cmd_retire(ns) or 0)
    raw = buf.getvalue().strip()
    parsed: dict[str, Any] = {}
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = {"raw_output": raw}
    return {
        "ok": rc == 0,
        "rc": rc,
        "conversation_id": from_cid,
        "recursive": recursive,
        "archive": archive,
        "detail": parsed,
    }


def run_atomic_rotate(
    *,
    from_cid: str,
    new_cid: str = "",
    level: str = "L0",
    role: str = "",
    slot: str = "",
    title: str = "",
    brief_file: str = "",
    brief: str = "",
    model: str = "",
    trigger: str = "yellow",
    manifest_path: str = "",
    shifts_dir: str = "",
    repo_root: str = "",
    project_id: str = "",
    epic_issue: int | str | None = None,
    ticket_issue: int | str | None = None,
    no_gh_issue: bool = False,
    prefix: str = "[SHIFT-ENDED]",
    archive: bool = True,
    recursive: bool = False,
    no_retire: bool = False,
    no_notify: bool = False,
    dry_run: bool = False,
    exclude_cids: list[str] | None = None,
    launch_fn: Callable[..., dict[str, Any]] | None = None,
    rebind_fn: Callable[..., tuple[dict[str, Any], int]] | None = None,
    retire_fn: Callable[..., dict[str, Any]] | None = None,
    org_bus_mod: Any = None,
) -> tuple[dict[str, Any], int]:
    """Execute atomic ``launch-one -> rebind -> retire --no-recursive`` shift rotation."""
    cleaned_from = str(from_cid or "").strip()
    if not cleaned_from:
        return (
            {
                "ok": False,
                "mode": "atomic_rotate",
                "error": "Provide --from-cid (or --conversation-id) to rotate.",
            },
            2,
        )

    cleaned_trigger = str(trigger or "yellow").strip().lower()
    if cleaned_trigger not in VALID_ATOMIC_TRIGGERS:
        return (
            {
                "ok": False,
                "mode": "atomic_rotate",
                "error": f"Invalid trigger {trigger!r}; expected one of {sorted(VALID_ATOMIC_TRIGGERS)}.",
            },
            2,
        )

    cleaned_new = str(new_cid or "").strip()
    if cleaned_new and cleaned_new == cleaned_from:
        return (
            {
                "ok": False,
                "mode": "atomic_rotate",
                "error": "new_cid must be distinct from from_cid.",
            },
            2,
        )

    norm_level = str(level or "L0").strip().upper() or "L0"
    eff_epic, eff_ticket = _resolve_effective_issue_binding(
        from_cid=cleaned_from,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        epic_issue=epic_issue,
        ticket_issue=ticket_issue,
        no_gh_issue=bool(no_gh_issue),
    )
    steps: list[dict[str, Any]] = []

    # Step 1: launch-one (or reuse supplied --new-cid)
    if cleaned_new:
        steps.append(
            {
                "step": "launch-one",
                "status": "skipped",
                "reason": "explicit_new_cid_provided",
                "conversation_id": cleaned_new,
            }
        )
    elif dry_run:
        cleaned_new = f"dry-run-successor-{cleaned_from[:8]}"
        steps.append(
            {
                "step": "launch-one",
                "status": "planned",
                "dry_run": True,
                "level": norm_level,
                "role": role,
                "slot": slot or f"{norm_level.lower()}-rotated",
                "title": title or f"[{norm_level}] Rotated successor of {cleaned_from[:8]}",
                "epic_issue": eff_epic,
                "ticket_issue": eff_ticket,
                "no_gh_issue": bool(no_gh_issue),
                "conversation_id": cleaned_new,
            }
        )
    else:
        ob = resolve_org_bus(org_bus_mod)
        launcher = launch_fn or _default_launch_successor
        launch_res = launcher(
            ob=ob,
            level=norm_level,
            role=role,
            slot=slot,
            title=title,
            brief_file=brief_file,
            brief=brief,
            model=model,
            repo_root=repo_root,
            shifts_dir=shifts_dir,
            from_cid=cleaned_from,
            project_id=project_id,
            epic_issue=eff_epic,
            ticket_issue=eff_ticket,
            no_gh_issue=bool(no_gh_issue),
        )
        cleaned_new = str(launch_res.get("conversation_id") or "").strip()
        steps.append(
            {
                "step": "launch-one",
                "status": "ok" if launch_res.get("ok") else "failed",
                **launch_res,
            }
        )
        if not launch_res.get("ok") or not cleaned_new:
            return (
                {
                    "ok": False,
                    "mode": "atomic_rotate",
                    "dry_run": False,
                    "from_cid": cleaned_from,
                    "new_cid": cleaned_new,
                    "level": norm_level,
                    "trigger": cleaned_trigger,
                    "error": "launch-one failed; aborted before rebind/retire to preserve live coordinator.",
                    "steps": steps,
                },
                1,
            )

    # Step 2: rebind active children from_cid -> new_cid
    if rebind_fn is None:
        from fractalpus.bus.rebind import rebind_children

        rebind_fn = rebind_children

    rebind_excludes = list(exclude_cids or [])
    if cleaned_new not in rebind_excludes:
        rebind_excludes.append(cleaned_new)

    rebind_res, rebind_rc = rebind_fn(
        manifest_path=manifest_path,
        new_parent_cid=cleaned_new,
        from_parent_cid=cleaned_from,
        dry_run=dry_run,
        no_notify=no_notify,
        exclude_cids=rebind_excludes,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
    )
    rebound_list = (
        rebind_res.get("rebound")
        if isinstance(rebind_res, dict) and isinstance(rebind_res.get("rebound"), list)
        else []
    )
    steps.append(
        {
            "step": "rebind",
            "status": "planned" if dry_run else ("ok" if rebind_rc == 0 else "failed"),
            "dry_run": dry_run,
            "from_parent": cleaned_from,
            "to_parent": cleaned_new,
            "rebound_count": len(rebound_list),
            "rc": rebind_rc,
            "detail": rebind_res,
        }
    )
    if rebind_rc != 0 and not dry_run:
        return (
            {
                "ok": False,
                "mode": "atomic_rotate",
                "dry_run": False,
                "from_cid": cleaned_from,
                "new_cid": cleaned_new,
                "level": norm_level,
                "trigger": cleaned_trigger,
                "error": f"rebind failed (rc={rebind_rc}); aborted before retire.",
                "steps": steps,
            },
            1,
        )
    if not dry_run and isinstance(rebind_res, dict):
        discovered_raw = rebind_res.get("discovered_count")
        discovered_count = int(discovered_raw) if isinstance(discovered_raw, int) else 0
        unchanged_list = (
            rebind_res.get("unchanged")
            if isinstance(rebind_res.get("unchanged"), list)
            else []
        )
        skipped_list = (
            rebind_res.get("skipped")
            if isinstance(rebind_res.get("skipped"), list)
            else []
        )
        notify_errors = (
            rebind_res.get("notify_errors")
            if isinstance(rebind_res.get("notify_errors"), list)
            else []
        )
        accounted_count = len(rebound_list) + len(unchanged_list) + len(skipped_list)
        if notify_errors or discovered_count > accounted_count:
            return (
                {
                    "ok": False,
                    "mode": "atomic_rotate",
                    "dry_run": False,
                    "from_cid": cleaned_from,
                    "new_cid": cleaned_new,
                    "level": norm_level,
                    "trigger": cleaned_trigger,
                    "error": (
                        f"incomplete rebind reconciliation "
                        f"(discovered={discovered_count}, accounted={accounted_count}, "
                        f"notify_errors={len(notify_errors)}); aborted before retire."
                    ),
                    "steps": steps,
                },
                1,
            )

    # Step 3: retire outgoing from_cid (--no-recursive by default!)
    if no_retire:
        steps.append(
            {
                "step": "retire",
                "status": "skipped",
                "reason": "no_retire_flag",
                "conversation_id": cleaned_from,
                "recursive": False,
                "archive": archive,
            }
        )
    elif dry_run:
        steps.append(
            {
                "step": "retire",
                "status": "planned",
                "dry_run": True,
                "conversation_id": cleaned_from,
                "recursive": bool(recursive),
                "archive": bool(archive),
                "prefix": prefix,
            }
        )
    else:
        retirer = retire_fn or _default_retire_old
        retire_res = retirer(
            from_cid=cleaned_from,
            archive=bool(archive),
            recursive=bool(recursive),
            prefix=prefix,
            shifts_dir=shifts_dir,
            repo_root=repo_root,
            dry_run=False,
        )
        steps.append(
            {
                "step": "retire",
                "status": "ok" if retire_res.get("ok") else "failed",
                **retire_res,
            }
        )
        if not retire_res.get("ok"):
            return (
                {
                    "ok": False,
                    "mode": "atomic_rotate",
                    "dry_run": False,
                    "from_cid": cleaned_from,
                    "new_cid": cleaned_new,
                    "level": norm_level,
                    "trigger": cleaned_trigger,
                    "error": "retire failed after successor launch and child rebind.",
                    "steps": steps,
                },
                1,
            )

    payload = {
        "ok": True,
        "mode": "atomic_rotate",
        "dry_run": bool(dry_run),
        "from_cid": cleaned_from,
        "new_cid": cleaned_new,
        "level": norm_level,
        "trigger": cleaned_trigger,
        "recursive": bool(recursive),
        "archive": bool(archive),
        "steps": steps,
    }
    return payload, 0


def cmd_atomic_rotate(args: argparse.Namespace) -> int:
    """CLI handler for atomic ``fractalpus bus rotate`` / ``rotate-shift``."""
    from_cid = (
        str(getattr(args, "from_cid", "") or "").strip()
        or str(getattr(args, "conversation_id", "") or "").strip()
    )
    new_cid = (
        str(getattr(args, "new_cid", "") or "").strip()
        or str(getattr(args, "new_conversation_id", "") or "").strip()
    )
    level = (
        str(getattr(args, "level", "") or "").strip()
        or str(getattr(args, "role_level", "") or "").strip()
        or "L0"
    )
    trigger = (
        str(getattr(args, "trigger", "") or "").strip()
        or str(getattr(args, "trigger_level", "") or "").strip()
        or "yellow"
    )
    recursive_arg = getattr(args, "recursive", None)
    effective_recursive = False if recursive_arg is None else bool(recursive_arg)
    archive_arg = getattr(args, "archive", None)
    effective_archive = True if archive_arg is None else bool(archive_arg)

    payload, rc = run_atomic_rotate(
        from_cid=from_cid,
        new_cid=new_cid,
        level=level,
        role=str(getattr(args, "role", "") or ""),
        slot=str(getattr(args, "slot", "") or ""),
        title=str(getattr(args, "title", "") or ""),
        brief_file=str(getattr(args, "brief_file", "") or ""),
        brief=str(getattr(args, "brief", "") or ""),
        model=str(getattr(args, "model", "") or ""),
        trigger=trigger,
        manifest_path=str(getattr(args, "manifest", "") or ""),
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        repo_root=str(getattr(args, "repo_root", "") or ""),
        project_id=str(getattr(args, "project_id", "") or ""),
        epic_issue=getattr(args, "epic", None),
        ticket_issue=getattr(args, "issue", None),
        no_gh_issue=bool(getattr(args, "no_gh_issue", False)),
        prefix=str(getattr(args, "prefix", "[SHIFT-ENDED]") or "[SHIFT-ENDED]"),
        archive=effective_archive,
        recursive=effective_recursive,
        no_retire=bool(getattr(args, "no_retire", False)),
        no_notify=bool(getattr(args, "no_notify", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        exclude_cids=list(getattr(args, "exclude_cid", None) or []),
    )
    stream = sys.stderr if rc == 2 else sys.stdout
    print(json.dumps(payload, indent=2), file=stream, flush=True)
    return rc


def run_shift_rotate(
    *,
    role_key: str = "",
    from_cid: str = "",
    new_cid: str = "",
    repo_root: str = "",
    shifts_dir: str = "",
    no_notify: bool = False,
    no_retire: bool = False,
    recursive: bool = False,
    archive: bool = True,
    dry_run: bool = False,
    level: str = "",
    role: str = "",
    slot: str = "",
    title: str = "",
    brief_file: str = "",
    brief: str = "",
    model: str = "",
    project_id: str = "",
    epic_issue: int | str | None = None,
    ticket_issue: int | str | None = None,
    no_gh_issue: bool = False,
    prefix: str = "[SHIFT-ENDED]",
    force: bool = False,
    live_cids: set[str] | list[str] | tuple[str, ...] | None = None,
    launch_fn: Callable[..., dict[str, Any]] | None = None,
    retire_fn: Callable[..., dict[str, Any]] | None = None,
    hygiene_fn: Callable[..., dict[str, Any]] | None = None,
    notify_fn: Callable[[str, str], dict[str, Any]] | None = None,
    org_bus_mod: Any = None,
) -> tuple[dict[str, Any], int]:
    """Atomically rotate a logical shift role (``@l0``, ``@cos-1``, etc.).

    Steps:
      (a) Rebind ``@role`` directory alias to ``new_cid``.
      (b) Rewrite both ``parent_conversation_id`` and ``parent_cid`` across
          ``shifts/active/*.json``, ``shifts/*.json``, and ``runs/*/pcp_card.json``
          (clearing both on the new L0 card when rotating ``@l0``).
      (c) & (d) Run shift hygiene (prune stale/orphaned active zombies & compact
          retired / ``level=unknown`` historical records) while preserving live
          conversations and live ``@role`` directory CIDs.
      (e) Optionally notify live children and archive predecessor non-recursively.
    """
    import pathlib

    from fractalpus.bus.rebind import rewrite_parent_references
    from fractalpus.bus.tidy import run_shift_hygiene
    from fractalpus.comms.directory import load_directory, rebind_logical_role

    norm_role_key = str(role_key or "").strip()
    if norm_role_key and not norm_role_key.startswith("@"):
        norm_role_key = f"@{norm_role_key}"

    effective_repo = (
        pathlib.Path(repo_root).resolve()
        if str(repo_root or "").strip()
        else pathlib.Path.cwd().resolve()
    )
    ops_dir = (
        effective_repo / ".ops"
        if str(repo_root or "").strip()
        else (
            pathlib.Path(shifts_dir).resolve().parent
            if str(shifts_dir or "").strip()
            else (effective_repo / ".ops")
        )
    )

    cleaned_from = str(from_cid or "").strip()
    if not cleaned_from and norm_role_key:
        snap = load_directory(ops_dir=ops_dir)
        entry = (
            snap.get("entries", {}).get(norm_role_key)
            if isinstance(snap, dict) and isinstance(snap.get("entries"), dict)
            else None
        )
        if isinstance(entry, dict):
            cleaned_from = str(entry.get("conversation_id") or entry.get("cid") or "").strip()

    if not cleaned_from:
        return (
            {
                "ok": False,
                "action": "shift_rotate",
                "error": "Provide --from-cid (or a bound --role-key) to rotate.",
            },
            2,
        )

    cleaned_new = str(new_cid or "").strip()
    if cleaned_new and cleaned_new == cleaned_from:
        return (
            {
                "ok": False,
                "action": "shift_rotate",
                "error": "--new-cid must be distinct from --from-cid.",
            },
            2,
        )

    norm_level = str(level or "").strip().upper()
    if not norm_level:
        norm_level = "L0" if norm_role_key.lower() == "@l0" else "L1"

    eff_epic, eff_ticket = _resolve_effective_issue_binding(
        from_cid=cleaned_from,
        shifts_dir=shifts_dir,
        repo_root=str(effective_repo),
        epic_issue=epic_issue,
        ticket_issue=ticket_issue,
        no_gh_issue=bool(no_gh_issue),
    )
    steps: list[dict[str, Any]] = []

    # Step 0: Launch successor if --new-cid omitted
    if cleaned_new:
        steps.append(
            {
                "step": "launch",
                "status": "skipped",
                "reason": "explicit_new_cid_provided",
                "conversation_id": cleaned_new,
            }
        )
    elif dry_run:
        cleaned_new = f"dry-run-successor-{cleaned_from[:8]}"
        steps.append(
            {
                "step": "launch",
                "status": "planned",
                "dry_run": True,
                "level": norm_level,
                "role": role or norm_role_key,
                "slot": slot or f"{norm_level.lower()}-rotated",
                "epic_issue": eff_epic,
                "ticket_issue": eff_ticket,
                "no_gh_issue": bool(no_gh_issue),
                "conversation_id": cleaned_new,
            }
        )
    else:
        ob = resolve_org_bus(org_bus_mod)
        launcher = launch_fn or _default_launch_successor
        launch_res = launcher(
            ob=ob,
            level=norm_level,
            role=role,
            slot=slot,
            title=title,
            brief_file=brief_file,
            brief=brief,
            model=model,
            repo_root=str(effective_repo),
            shifts_dir=shifts_dir,
            from_cid=cleaned_from,
            project_id=project_id,
            epic_issue=eff_epic,
            ticket_issue=eff_ticket,
            no_gh_issue=bool(no_gh_issue),
        )
        cleaned_new = str(launch_res.get("conversation_id") or "").strip()
        steps.append(
            {
                "step": "launch",
                "status": "ok" if launch_res.get("ok") else "failed",
                **launch_res,
            }
        )
        if not launch_res.get("ok") or not cleaned_new:
            return (
                {
                    "ok": False,
                    "action": "shift_rotate",
                    "dry_run": False,
                    "role_key": norm_role_key,
                    "from_cid": cleaned_from,
                    "new_cid": cleaned_new,
                    "error": "Successor launch failed; aborted before directory rebind/retire.",
                    "steps": steps,
                },
                1,
            )

    # Step (a): Rebind @role directory alias
    rebind_dir_res: dict[str, Any] = {"status": "skipped", "role_key": norm_role_key}
    if norm_role_key:
        if dry_run:
            rebind_dir_res = {
                "status": "planned",
                "dry_run": True,
                "role_key": norm_role_key,
                "from_cid": cleaned_from,
                "new_cid": cleaned_new,
            }
        else:
            try:
                entry = rebind_logical_role(
                    norm_role_key,
                    cleaned_new,
                    old_cid=cleaned_from,
                    slot=(slot or None),
                    force=force,
                    ops_dir=ops_dir,
                )
                rebind_dir_res = {
                    "status": "ok",
                    "role_key": norm_role_key,
                    "from_cid": cleaned_from,
                    "new_cid": cleaned_new,
                    "rotation_seq": entry.get("rotation_seq"),
                    "entry": entry,
                }
            except ValueError as exc:
                steps.append({"step": "rebind_directory", "status": "failed", "error": str(exc)})
                return (
                    {
                        "ok": False,
                        "action": "shift_rotate",
                        "dry_run": False,
                        "role_key": norm_role_key,
                        "from_cid": cleaned_from,
                        "new_cid": cleaned_new,
                        "error": f"Directory rebind failed: {exc}",
                        "steps": steps,
                    },
                    2,
                )
    steps.append({"step": "rebind_directory", **rebind_dir_res})

    # Step (b): Rewrite parent_conversation_id & parent_cid across shifts & runs
    parent_rewrite = rewrite_parent_references(
        from_cid=cleaned_from,
        new_cid=cleaned_new,
        role_key=norm_role_key,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        dry_run=dry_run,
    )
    steps.append(
        {
            "step": "rewrite_parent_references",
            "status": "planned" if dry_run else ("ok" if parent_rewrite.get("ok") else "failed"),
            "rewritten_count": parent_rewrite.get("rewritten_count", 0),
            "cleared_new_l0_count": len(parent_rewrite.get("cleared_new_l0_cards") or []),
            "detail": parent_rewrite,
        }
    )

    # Step (e-1): Optionally notify live children
    notifications: list[dict[str, Any]] = []
    if no_notify:
        steps.append({"step": "notify", "status": "skipped", "reason": "no_notify_flag"})
    else:
        child_cids: list[str] = []
        seen_children: set[str] = set()
        for rec in parent_rewrite.get("rewritten") or []:
            ccid = str(rec.get("cid") or "").strip()
            if ccid and ccid not in {cleaned_from, cleaned_new} and ccid not in seen_children:
                seen_children.add(ccid)
                child_cids.append(ccid)
        if dry_run:
            steps.append(
                {
                    "step": "notify",
                    "status": "planned",
                    "dry_run": True,
                    "target_cids": child_cids,
                }
            )
        else:
            sender = notify_fn
            if sender is None:
                try:
                    ob = resolve_org_bus(org_bus_mod)
                    sender = getattr(ob, "send_conversation_message", None)
                except Exception:  # noqa: BLE001
                    sender = None
            msg = (
                f"[SHIFT-ROTATE] Parent {norm_role_key or 'coordinator'} rotated "
                f"from {cleaned_from} to {cleaned_new}. Report future updates to {cleaned_new}."
            )
            for ccid in child_cids:
                if not callable(sender):
                    notifications.append({"cid": ccid, "sent": False, "error": "send_unavailable"})
                    continue
                try:
                    receipt = sender(ccid, msg)
                    notifications.append({"cid": ccid, "sent": True, "receipt": receipt})
                except Exception as exc:  # noqa: BLE001
                    notifications.append({"cid": ccid, "sent": False, "error": str(exc)})
            steps.append(
                {
                    "step": "notify",
                    "status": "ok",
                    "notified_count": sum(1 for n in notifications if n.get("sent")),
                    "notifications": notifications,
                }
            )

    # Steps (c) & (d): Shift hygiene (prune stale active zombies & compact root shifts)
    hygiene_runner = hygiene_fn or run_shift_hygiene
    hygiene_res = hygiene_runner(
        repo_root=repo_root,
        shifts_dir=shifts_dir,
        dry_run=dry_run,
        live_cids=live_cids,
        preserve_cids={cleaned_new},
        org_bus_mod=org_bus_mod,
    )
    steps.append(
        {
            "step": "hygiene",
            "status": "planned" if dry_run else ("ok" if hygiene_res.get("ok") else "failed"),
            "pruned_active_count": hygiene_res.get("pruned_active_count", 0),
            "archived_root_count": hygiene_res.get("archived_root_count", 0),
            "pruned_sidecars_count": hygiene_res.get("pruned_sidecars_count", 0),
            "detail": hygiene_res,
        }
    )

    # Step (e-2): Optionally retire predecessor non-recursively by default
    retire_res: dict[str, Any] = {}
    if no_retire:
        retire_res = {
            "status": "skipped",
            "reason": "no_retire_flag",
            "conversation_id": cleaned_from,
            "recursive": False,
        }
        steps.append({"step": "retire", **retire_res})
    elif dry_run:
        retire_res = {
            "status": "planned",
            "dry_run": True,
            "conversation_id": cleaned_from,
            "recursive": bool(recursive),
            "archive": bool(archive),
            "prefix": prefix,
        }
        steps.append({"step": "retire", **retire_res})
    else:
        retirer = retire_fn or _default_retire_old
        retire_res = retirer(
            from_cid=cleaned_from,
            archive=bool(archive),
            recursive=bool(recursive),
            prefix=prefix,
            shifts_dir=shifts_dir,
            repo_root=repo_root,
            dry_run=False,
        )
        steps.append(
            {
                "step": "retire",
                "status": "ok" if retire_res.get("ok") else "failed",
                **retire_res,
            }
        )
        if not retire_res.get("ok"):
            return (
                {
                    "ok": False,
                    "action": "shift_rotate",
                    "dry_run": False,
                    "role_key": norm_role_key,
                    "from_cid": cleaned_from,
                    "new_cid": cleaned_new,
                    "error": "Predecessor retire failed after directory rebind and parent rewrite.",
                    "rebind_directory": rebind_dir_res,
                    "parent_rewrite": parent_rewrite,
                    "hygiene": hygiene_res,
                    "notifications": notifications,
                    "retire": retire_res,
                    "steps": steps,
                },
                1,
            )

    payload = {
        "ok": True,
        "action": "shift_rotate",
        "dry_run": bool(dry_run),
        "role_key": norm_role_key,
        "from_cid": cleaned_from,
        "new_cid": cleaned_new,
        "recursive": bool(recursive),
        "archive": bool(archive),
        "rebind_directory": rebind_dir_res,
        "parent_rewrite": parent_rewrite,
        "hygiene": hygiene_res,
        "notifications": notifications,
        "retire": retire_res,
        "steps": steps,
    }
    return payload, 0


__all__ = [
    "VALID_ATOMIC_TRIGGERS",
    "cmd_atomic_rotate",
    "run_atomic_rotate",
    "run_shift_rotate",
]
