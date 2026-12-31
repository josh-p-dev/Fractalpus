"""Active intake dispatcher for untriaged sole-founder GitHub Discussions."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fractalpus.security.prompt_injection_firewall import TRUST_TIER_SOLE_FOUNDER

SCHEMA_VERSION = "1.0"
DEFAULT_RECIPIENTS: tuple[str, ...] = ("@l0", "@cos-3")
DISPATCH_STATE_RELPATH = Path(".ops") / "feedback" / "intake_dispatch_state.json"
ALERTS_LOG_RELPATH = Path(".ops") / "feedback" / "untriaged_founder_alerts.jsonl"
INTAKE_DIR_RELPATH = Path(".ops") / "feedback" / "intake"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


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


def _is_card_untriaged_founder(card: dict[str, Any]) -> bool:
    if card.get("trust_tier") != TRUST_TIER_SOLE_FOUNDER:
        return False
    if bool(card.get("triaged", False)):
        return False
    if bool(card.get("closed", False)):
        return False
    return not (card.get("linked_issue") or card.get("linked_epic"))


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


__all__ = [
    "ALERTS_LOG_RELPATH",
    "DEFAULT_RECIPIENTS",
    "DISPATCH_STATE_RELPATH",
    "INTAKE_DIR_RELPATH",
    "SCHEMA_VERSION",
    "dispatch_untriaged_intake_alerts",
    "find_untriaged_founder_discussions",
    "format_untriaged_banner",
]
