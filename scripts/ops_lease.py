"""Scoped single-box ops lease helper (`.ops/leases/<lease_id>.json`).

Supports creating, loading, validating, and revoking short-lived ops leases
such as `--role executor --lease-shell --ttl 30m`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
import uuid

_TTL_TOKEN_RE = re.compile(r"(\d+)\s*([smhd])", re.IGNORECASE)
_TTL_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
}


def parse_ttl(ttl: str) -> int:
    """Parse a TTL string such as ``30m``, ``1h``, ``90s``, or ``1h30m`` into seconds."""
    if not isinstance(ttl, str) or not ttl.strip():
        raise ValueError(f"Invalid TTL: {ttl!r}")

    text = ttl.strip()
    if text.isdigit():
        seconds = int(text)
        if seconds <= 0:
            raise ValueError(f"TTL must be positive: {ttl!r}")
        return seconds

    pos = 0
    total = 0
    for match in _TTL_TOKEN_RE.finditer(text):
        if match.start() != pos:
            raise ValueError(f"Invalid TTL syntax: {ttl!r}")
        amount = int(match.group(1))
        unit = match.group(2).lower()
        total += amount * _TTL_UNIT_SECONDS[unit]
        pos = match.end()

    if pos != len(text) or total <= 0:
        raise ValueError(f"Invalid TTL: {ttl!r}")
    return total


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def lease_path(lease_id: str, repo_root: Path | str = ".") -> Path:
    """Return the JSON path for a lease ID under ``<repo_root>/.ops/leases``."""
    safe_id = Path(lease_id).name
    if not safe_id or safe_id != lease_id or safe_id in {".", ".."}:
        raise ValueError(f"Invalid lease_id: {lease_id!r}")
    return Path(repo_root) / ".ops" / "leases" / f"{safe_id}.json"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def create_lease(
    *,
    role: str,
    lease_shell: bool = False,
    ttl: str = "30m",
    target_box: str = "local",
    owner_cid: str = "",
    lease_id: str | None = None,
    repo_root: Path | str = ".",
    now: datetime | None = None,
) -> dict:
    """Create and persist a new active ops lease JSON file."""
    seconds = parse_ttl(ttl)
    created = (now or _utc_now()).astimezone(timezone.utc)
    expires = created + timedelta(seconds=seconds)
    resolved_id = lease_id or f"lease-{uuid.uuid4().hex[:12]}"

    record = {
        "lease_id": resolved_id,
        "role": role,
        "lease_shell": bool(lease_shell),
        "target_box": target_box,
        "owner_cid": owner_cid,
        "created_at": _format_iso(created),
        "expires_at": _format_iso(expires),
        "status": "active",
    }
    _write_json(lease_path(resolved_id, repo_root), record)
    return record


def load_lease(lease_id: str, repo_root: Path | str = ".") -> dict:
    """Load a lease record from ``.ops/leases/<lease_id>.json``."""
    path = lease_path(lease_id, repo_root)
    return json.loads(path.read_text(encoding="utf-8"))


def is_lease_valid(lease: dict, now: datetime | None = None) -> bool:
    """Return True iff the lease has ``status == 'active'`` and is non-expired."""
    if not isinstance(lease, dict) or lease.get("status") != "active":
        return False
    expires_raw = lease.get("expires_at")
    if not isinstance(expires_raw, str) or not expires_raw.strip():
        return False
    current = (now or _utc_now()).astimezone(timezone.utc)
    return current < _parse_iso(expires_raw)


def find_active_leases(
    repo_root: Path | str = ".",
    now: datetime | None = None,
) -> list[dict]:
    """Return all active, non-expired lease records under ``<repo_root>/.ops/leases``."""
    leases_dir = Path(repo_root) / ".ops" / "leases"
    if not leases_dir.is_dir():
        return []
    current = (now or _utc_now()).astimezone(timezone.utc)
    active: list[dict] = []
    for path in sorted(leases_dir.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8-sig"))
            valid = is_lease_valid(record, now=current)
        except Exception:
            continue
        if valid:
            active.append(record)
    return active


def revoke_lease(
    lease_id: str,
    repo_root: Path | str = ".",
    *,
    reason: str = "",
    now: datetime | None = None,
) -> dict:
    """Mark an existing lease as ``revoked`` and persist the updated file."""
    path = lease_path(lease_id, repo_root)
    record = load_lease(lease_id, repo_root)
    record["status"] = "revoked"
    record["revoked_at"] = _format_iso(now or _utc_now())
    if reason:
        record["revoked_reason"] = reason
    _write_json(path, record)
    return record


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage scoped single-box ops leases.")
    parser.add_argument("--repo-root", default=".", help="Repository root containing .ops/leases/")
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="Create an active ops lease.")
    p_create.add_argument("--role", default="executor", help="Lease role (default: executor)")
    p_create.add_argument("--lease-shell", action="store_true", help="Allow scoped shell lease")
    p_create.add_argument("--ttl", default="30m", help="Lease TTL (e.g. 30m, 1h, 90s)")
    p_create.add_argument("--target-box", default="local", help="Target host/box identifier")
    p_create.add_argument("--owner-cid", default="", help="Owner conversation ID")
    p_create.add_argument("--lease-id", default=None, help="Optional explicit lease ID")

    p_check = sub.add_parser("check", help="Validate whether a lease is active and non-expired.")
    p_check.add_argument("--lease-id", required=True, help="Lease ID to validate")

    p_revoke = sub.add_parser("revoke", help="Revoke/release an existing lease.")
    p_revoke.add_argument("--lease-id", required=True, help="Lease ID to revoke")
    p_revoke.add_argument("--reason", default="", help="Optional revocation reason")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "create":
        record = create_lease(
            role=args.role,
            lease_shell=args.lease_shell,
            ttl=args.ttl,
            target_box=args.target_box,
            owner_cid=args.owner_cid,
            lease_id=args.lease_id,
            repo_root=args.repo_root,
        )
        print(json.dumps(record, indent=2))
        return 0
    if args.command == "check":
        record = load_lease(args.lease_id, args.repo_root)
        valid = is_lease_valid(record)
        print(json.dumps({"lease_id": args.lease_id, "valid": valid, "status": record.get("status")}))
        return 0 if valid else 1
    if args.command == "revoke":
        record = revoke_lease(args.lease_id, args.repo_root, reason=args.reason)
        print(json.dumps(record, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
