"""Active intake dispatcher for untriaged sole-founder GitHub Discussions."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.security.prompt_injection_firewall import TRUST_TIER_SOLE_FOUNDER

SCHEMA_VERSION = "1.0"
DEFAULT_RECIPIENTS: tuple[str, ...] = ("@l0", "@cos-3")
DISPATCH_STATE_RELPATH = Path(".ops") / "feedback" / "intake_dispatch_state.json"
ALERTS_LOG_RELPATH = Path(".ops") / "feedback" / "untriaged_founder_alerts.jsonl"
INTAKE_DIR_RELPATH = Path(".ops") / "feedback" / "intake"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_dispatch_state(state_path: Path) -> dict[str, Any]:
    raw = _read_json_dict(state_path)
    dispatched = raw.get("dispatched_numbers")
    if not isinstance(dispatched, dict):
        dispatched = {}
    return {
        "schema_version": SCHEMA_VERSION,
        "dispatched_numbers": dispatched,
        "updated_utc": str(raw.get("updated_utc") or ""),
    }


_CLOSED_CARD_STATES: frozenset[str] = frozenset({"CLOSED", "RESOLVED"})
_CLOSED_STATE_REASONS: frozenset[str] = frozenset({"RESOLVED", "DUPLICATE", "OUTDATED"})


def _is_card_untriaged_founder(card: dict[str, Any]) -> bool:
    if card.get("trust_tier") != TRUST_TIER_SOLE_FOUNDER:
        return False
    if bool(card.get("triaged", False)):
        return False
    if bool(card.get("closed", False)) or bool(card.get("resolved", False)):
        return False
    state = str(card.get("state") or card.get("status") or "").strip().upper()
    if state in _CLOSED_CARD_STATES:
        return False
    state_reason = str(card.get("state_reason") or "").strip().upper()
    if state_reason in _CLOSED_STATE_REASONS:
        return False
    return not (card.get("linked_issue") or card.get("linked_epic"))


def _is_card_closed_or_resolved(card: dict[str, Any]) -> bool:
    if bool(card.get("closed", False)) or bool(card.get("resolved", False)):
        return True
    state = str(card.get("state") or card.get("status") or "").strip().upper()
    if state in _CLOSED_CARD_STATES:
        return True
    state_reason = str(card.get("state_reason") or "").strip().upper()
    return state_reason in _CLOSED_STATE_REASONS


def prune_resolved_from_cache(
    repo_root: str | Path,
    discussion_numbers: list[int] | tuple[int, ...] | set[int] | None = None,
    *,
    reason: str = "RESOLVED",
    remove_cards: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prune closed/RESOLVED discussions from the local intake cache and dispatch state."""
    root = Path(repo_root).expanduser()
    intake_dir = root / INTAKE_DIR_RELPATH
    state_path = root / DISPATCH_STATE_RELPATH
    norm_reason = str(reason or "RESOLVED").strip().upper() or "RESOLVED"

    target_nums: set[int] | None = None
    if discussion_numbers is not None:
        target_nums = {int(n) for n in discussion_numbers if int(n) > 0}

    pruned_cards: list[int] = []
    pruned_state_keys: list[str] = []

    if intake_dir.is_dir():
        for card_path in sorted(intake_dir.glob("discussion_*.json")):
            card = _read_json_dict(card_path)
            if not card:
                continue
            disc_num = _discussion_sort_key(card)
            if disc_num <= 0:
                continue
            if target_nums is not None:
                if disc_num not in target_nums:
                    continue
            elif not _is_card_closed_or_resolved(card):
                continue

            pruned_cards.append(disc_num)
            if dry_run:
                continue
            if remove_cards:
                try:
                    card_path.unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                updated_card = dict(card)
                updated_card["closed"] = True
                updated_card["resolved"] = True
                updated_card["triaged"] = True
                updated_card["state"] = "CLOSED"
                updated_card["state_reason"] = norm_reason
                updated_card["resolved_utc"] = _utc_now_iso()
                _write_json_atomic(card_path, updated_card)

    state = _load_dispatch_state(state_path)
    dispatched_numbers: dict[str, Any] = dict(state["dispatched_numbers"])
    keys_to_drop = {str(n) for n in pruned_cards}
    if target_nums is not None:
        keys_to_drop.update(str(n) for n in target_nums)

    for key in sorted(keys_to_drop):
        if key in dispatched_numbers:
            pruned_state_keys.append(key)
            if not dry_run:
                dispatched_numbers.pop(key, None)

    if not dry_run and pruned_state_keys and state_path.is_file():
        _write_json_atomic(
            state_path,
            {
                "schema_version": SCHEMA_VERSION,
                "dispatched_numbers": dispatched_numbers,
                "updated_utc": _utc_now_iso(),
            },
        )

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "reason": norm_reason,
        "pruned_cards": sorted(set(pruned_cards)),
        "pruned_state_keys": sorted(set(pruned_state_keys)),
        "state_path": str(state_path),
    }


def _discussion_sort_key(card: dict[str, Any]) -> int:
    raw = card.get("discussion_number")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def find_untriaged_founder_discussions(
    repo_root: str | Path,
) -> list[dict[str, Any]]:
    """Scan intake cards and return untriaged sole-founder discussions sorted by number."""
    root = Path(repo_root).expanduser()
    intake_dir = root / INTAKE_DIR_RELPATH
    if not intake_dir.is_dir():
        return []

    found: list[dict[str, Any]] = []
    for card_path in sorted(intake_dir.glob("discussion_*.json")):
        card = _read_json_dict(card_path)
        if not card or not _is_card_untriaged_founder(card):
            continue
        found.append(card)

    found.sort(key=_discussion_sort_key)
    return found


def _make_alert_id(discussion_number: int, updated_at: str) -> str:
    digest = hashlib.sha256(
        f"founder_intake:{discussion_number}:{updated_at}".encode()
    ).hexdigest()[:12]
    return f"intake-alert-{discussion_number}-{digest}"


def _card_display_title(card: dict[str, Any]) -> str:
    title = card.get("full_title") or card.get("sanitized_title") or ""
    return str(title).strip().replace("\n", " ")[:120]


def _default_bus_send(recipient: str, message: str, alert_record: dict[str, Any]) -> bool:
    try:
        from fractalpus.bus import bus_send  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return False
    try:
        bus_send(recipient=recipient, message=message, metadata=alert_record)
        return True
    except Exception:  # noqa: BLE001
        return False


def dispatch_untriaged_intake_alerts(
    repo_root: str | Path,
    *,
    dry_run: bool = False,
    bus_sender: Any = None,
    recipients: tuple[str, ...] = DEFAULT_RECIPIENTS,
) -> dict[str, Any]:
    """Emit durable alerts and bus notifications for newly untriaged founder discussions."""
    root = Path(repo_root).expanduser()
    state_path = root / DISPATCH_STATE_RELPATH
    alerts_log_path = root / ALERTS_LOG_RELPATH

    state = _load_dispatch_state(state_path)
    dispatched_numbers: dict[str, Any] = dict(state["dispatched_numbers"])

    untriaged = find_untriaged_founder_discussions(root)
    dispatched: list[dict[str, Any]] = []
    skipped_dedup = 0

    for card in untriaged:
        disc_num = _discussion_sort_key(card)
        if disc_num <= 0:
            continue
        updated_at = str(card.get("updated_at") or "").strip()
        num_key = str(disc_num)
        prev = dispatched_numbers.get(num_key)
        if isinstance(prev, dict) and str(prev.get("updated_at") or "").strip() == updated_at:
            skipped_dedup += 1
            continue

        title = _card_display_title(card)
        alert_id = _make_alert_id(disc_num, updated_at)
        now_iso = _utc_now_iso()
        alert_record = {
            "schema_version": SCHEMA_VERSION,
            "alert_id": alert_id,
            "discussion_number": disc_num,
            "discussion_id": str(card.get("discussion_id") or ""),
            "url": str(card.get("url") or ""),
            "title": title,
            "updated_at": updated_at,
            "recipients": list(recipients),
            "dispatched_utc": now_iso,
        }
        message = (
            f"[UNTRIAGED_FOUNDER_DISCUSSIONS] #{disc_num}: {title}"
            + (f" ({alert_record['url']})" if alert_record["url"] else "")
        )

        delivery: dict[str, bool] = {}
        if not dry_run:
            alerts_log_path.parent.mkdir(parents=True, exist_ok=True)
            with alerts_log_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(alert_record, sort_keys=True) + "\n")
            for recipient in recipients:
                if bus_sender is not None:
                    try:
                        bus_sender(recipient, message, alert_record)
                        delivery[recipient] = True
                    except Exception:  # noqa: BLE001
                        delivery[recipient] = False
                else:
                    delivery[recipient] = _default_bus_send(recipient, message, alert_record)

            dispatched_numbers[num_key] = {
                "discussion_number": disc_num,
                "updated_at": updated_at,
                "alert_id": alert_id,
                "dispatched_utc": now_iso,
            }

        alert_record["delivery"] = delivery
        dispatched.append(alert_record)

    if not dry_run and dispatched:
        _write_json_atomic(
            state_path,
            {
                "schema_version": SCHEMA_VERSION,
                "dispatched_numbers": dispatched_numbers,
                "updated_utc": _utc_now_iso(),
            },
        )

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "found_count": len(untriaged),
        "dispatched_count": len(dispatched),
        "skipped_dedup": skipped_dedup,
        "dispatched": dispatched,
        "state_path": str(state_path),
        "alerts_log_path": str(alerts_log_path),
    }


def format_untriaged_banner(repo_root: str | Path) -> str:
    """Return a concise banner for untriaged sole-founder discussions, or empty string."""
    untriaged = find_untriaged_founder_discussions(repo_root)
    if not untriaged:
        return ""

    shown = untriaged[:5]
    entries = [
        f"#{_discussion_sort_key(card)} ({_card_display_title(card)})"
        for card in shown
    ]
    remainder = len(untriaged) - len(shown)
    suffix = f" (+{remainder} more)" if remainder > 0 else ""
    return (
        f"[UNTRIAGED_FOUNDER_DISCUSSIONS] {len(untriaged)} open founder discussion(s) "
        f"awaiting triage: {', '.join(entries)}{suffix}"
    )


def _interpret_remote_state(val: Any) -> bool | None:
    """Return True if closed/resolved, False if open, or None if unknown."""
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        norm = val.strip().upper()
        if norm in _CLOSED_CARD_STATES:
            return True
        if norm == "OPEN":
            return False
        return None
    if isinstance(val, dict):
        return _is_card_closed_or_resolved(val)
    return None


def reconcile_cached_discussions(
    repo_root: str | Path,
    *,
    github_state_fetcher: Any = None,
    closed_numbers: list[int] | tuple[int, ...] | set[int] | None = None,
    open_numbers: list[int] | tuple[int, ...] | set[int] | None = None,
    reason: str = "RESOLVED",
    remove_cards: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Reconcile cached intake discussion cards against remote closed/RESOLVED state."""
    root = Path(repo_root).expanduser()
    intake_dir = root / INTAKE_DIR_RELPATH
    candidate_set: set[int] = set()

    if intake_dir.is_dir():
        for card_path in sorted(intake_dir.glob("discussion_*.json")):
            card = _read_json_dict(card_path)
            if not card or _is_card_closed_or_resolved(card):
                continue
            disc_num = _discussion_sort_key(card)
            if disc_num > 0:
                candidate_set.add(disc_num)

    candidate_numbers = sorted(candidate_set)
    if not candidate_numbers:
        return {
            "ok": True,
            "offline": False,
            "dry_run": bool(dry_run),
            "checked_numbers": [],
            "closed_numbers": [],
            "pruned_cards": [],
            "pruned_state_keys": [],
        }

    if github_state_fetcher is None and closed_numbers is None and open_numbers is None:
        return {
            "ok": True,
            "offline": True,
            "dry_run": bool(dry_run),
            "checked_numbers": candidate_numbers,
            "closed_numbers": [],
            "pruned_cards": [],
            "pruned_state_keys": [],
        }

    to_prune: set[int] = set()
    if closed_numbers is not None:
        closed_set = {int(n) for n in closed_numbers if int(n) > 0}
        to_prune.update(candidate_set & closed_set)

    if open_numbers is not None:
        open_set = {int(n) for n in open_numbers if int(n) > 0}
        to_prune.update(candidate_set - open_set)

    if github_state_fetcher is not None:
        try:
            remote_states = github_state_fetcher(candidate_numbers)
        except Exception:  # noqa: BLE001
            return {
                "ok": True,
                "offline": True,
                "dry_run": bool(dry_run),
                "checked_numbers": candidate_numbers,
                "closed_numbers": [],
                "pruned_cards": [],
                "pruned_state_keys": [],
            }
        if isinstance(remote_states, dict):
            for raw_num, raw_state in remote_states.items():
                try:
                    num = int(raw_num)
                except (TypeError, ValueError):
                    continue
                if num not in candidate_set:
                    continue
                is_closed = _interpret_remote_state(raw_state)
                if is_closed is True:
                    to_prune.add(num)
                elif is_closed is False:
                    to_prune.discard(num)

    closed_to_prune = sorted(to_prune)
    if not closed_to_prune:
        return {
            "ok": True,
            "offline": False,
            "dry_run": bool(dry_run),
            "checked_numbers": candidate_numbers,
            "closed_numbers": [],
            "pruned_cards": [],
            "pruned_state_keys": [],
        }

    prune_result = prune_resolved_from_cache(
        root,
        discussion_numbers=closed_to_prune,
        reason=reason,
        remove_cards=remove_cards,
        dry_run=dry_run,
    )
    return {
        "ok": True,
        "offline": False,
        "dry_run": bool(dry_run),
        "checked_numbers": candidate_numbers,
        "closed_numbers": closed_to_prune,
        "pruned_cards": prune_result.get("pruned_cards", []),
        "pruned_state_keys": prune_result.get("pruned_state_keys", []),
    }


__all__ = [
    "ALERTS_LOG_RELPATH",
    "DEFAULT_RECIPIENTS",
    "DISPATCH_STATE_RELPATH",
    "INTAKE_DIR_RELPATH",
    "SCHEMA_VERSION",
    "dispatch_untriaged_intake_alerts",
    "find_untriaged_founder_discussions",
    "format_untriaged_banner",
    "prune_resolved_from_cache",
    "reconcile_cached_discussions",
]
