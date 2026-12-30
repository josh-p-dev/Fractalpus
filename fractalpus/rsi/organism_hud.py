# wiring-exempt: reason=Dedicated read-only <150ms operator CLI executive HUD (issue #4948); intentionally invoked on-demand via CLI cell expiry=2027-06-30
"""Fast, pure-stdlib Living Organism Executive HUD & JSON proof receipt.

Aggregates 7 live telemetry sections in <150ms with zero subprocesses:
- organ_activation_audit
- orphan_sweep_audit
- degraded_organs
- compounding_scorecard
- depot_parity
- multiseat
- release_version

Honors the Honesty Ladder: missing local telemetry files always report
``status="unavailable"`` rather than fabricated green numbers.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi.compounding_scorecard import compute_compounding_scorecard

SCHEMA_VERSION = "1.0"
_PYPROJECT_VERSION_RE = re.compile(r'^\s*version\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
_SYSTEM_KEYS = ("s0_blood", "s1_jev", "s2_deepseek_floor", "s2_swarm")


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _rel_path(path: Path, repo_root: Path) -> str:
    try:
        return path.relative_to(repo_root).as_posix()
    except ValueError:
        return path.as_posix()


def _read_json(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def _coerce_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str):
        try:
            return int(val.strip())
        except ValueError:
            return None
    return None


def _coerce_bool(val: Any) -> bool | None:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "ok", "pass", "passed", "parity", "in_parity"):
            return True
        if low in ("0", "false", "no", "fail", "failed", "drift", "degraded"):
            return False
    return None


@dataclass(frozen=True)
class OrganismHudSnapshot:
    schema_version: str
    generated_utc: str
    repo_root: str
    elapsed_ms: float
    organ_activation_audit: dict[str, Any]
    orphan_sweep_audit: dict[str, Any]
    degraded_organs: dict[str, Any]
    compounding_scorecard: dict[str, Any]
    depot_parity: dict[str, Any]
    multiseat: dict[str, Any]
    release_version: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_utc": self.generated_utc,
            "repo_root": self.repo_root,
            "elapsed_ms": self.elapsed_ms,
            "organ_activation_audit": dict(self.organ_activation_audit),
            "orphan_sweep_audit": dict(self.orphan_sweep_audit),
            "degraded_organs": dict(self.degraded_organs),
            "compounding_scorecard": dict(self.compounding_scorecard),
            "depot_parity": dict(self.depot_parity),
            "multiseat": dict(self.multiseat),
            "release_version": dict(self.release_version),
        }


def _collect_organ_activation(root: Path, scorecard: Mapping[str, Any]) -> dict[str, Any]:
    org = scorecard.get("organ_activation_audit", {})
    active_count = int(org.get("active_count", 0) or 0)
    total_count = int(org.get("total_count", 0) or 0)
    source_path = str(org.get("source_path") or ".ops/organ_activation_audit.json")

    audit_path = root / ".ops" / "organ_activation_audit.json"
    if total_count == 0 and audit_path.is_file():
        data = _read_json(audit_path)
        if isinstance(data, Mapping):
            source_path = _rel_path(audit_path, root)
            a_val = _coerce_int(data.get("active_count"))
            t_val = _coerce_int(data.get("total_count"))
            if a_val is not None and t_val is not None:
                active_count, total_count = a_val, t_val
            elif isinstance(data.get("organs"), list):
                organs = data["organs"]
                total_count = len(organs)
                active_count = sum(
                    1
                    for item in organs
                    if isinstance(item, Mapping)
                    and (
                        item.get("active") is True
                        or item.get("live") is True
                        or str(item.get("status", "")).strip().lower() in ("active", "live", "ok", "healthy")
                    )
                )

    if total_count == 0:
        return {
            "status": "unavailable",
            "active_count": 0,
            "total_count": 0,
            "ratio": 0.0,
            "summary": "unavailable (no local audit receipt)",
            "source_path": source_path,
        }

    ratio = round(active_count / total_count, 4)
    status = "ok" if active_count == total_count else "degraded"
    return {
        "status": status,
        "active_count": active_count,
        "total_count": total_count,
        "ratio": ratio,
        "summary": f"{active_count}/{total_count} ACTIVE_LIVE",
        "source_path": source_path,
    }


def _collect_orphan_sweep(root: Path) -> dict[str, Any]:
    candidates = (
        root / ".ops" / "orphan_sweep_audit.json",
        root / ".ops" / "orphan_sweep.json",
    )
    chosen: Path | None = None
    data: Any = None
    for path in candidates:
        if path.is_file():
            chosen = path
            data = _read_json(path)
            break

    if chosen is None or not isinstance(data, Mapping):
        return {
            "status": "unavailable",
            "orphan_count": None,
            "scanned_count": None,
            "summary": "unavailable (no local orphan sweep receipt)",
            "source_path": _rel_path(candidates[0], root),
        }

    orphan_count = _coerce_int(data.get("orphan_count"))
    if orphan_count is None and isinstance(data.get("orphans"), list):
        orphan_count = len(data["orphans"])
    scanned_count = _coerce_int(data.get("scanned_count"))
    if scanned_count is None:
        scanned_count = _coerce_int(data.get("total_scanned"))

    if orphan_count is None:
        return {
            "status": "unavailable",
            "orphan_count": None,
            "scanned_count": scanned_count,
            "summary": "unavailable (malformed orphan sweep receipt)",
            "source_path": _rel_path(chosen, root),
        }

    status = "ok" if orphan_count == 0 else "degraded"
    scanned_part = f" / {scanned_count} scanned" if scanned_count is not None else ""
    summary = f"{orphan_count} orphans{scanned_part}"
    return {
        "status": status,
        "orphan_count": orphan_count,
        "scanned_count": scanned_count,
        "summary": summary,
        "source_path": _rel_path(chosen, root),
    }


def _collect_degraded_organs(root: Path, scorecard: Mapping[str, Any]) -> dict[str, Any]:
    path = root / ".ops" / "degraded_organs.jsonl"
    source_path = _rel_path(path, root)
    if not path.is_file():
        return {
            "status": "unavailable",
            "active_count": 0,
            "expired_count": 0,
            "zero_rot": None,
            "summary": "unavailable (no local degraded_organs ledger)",
            "source_path": source_path,
        }

    rot = scorecard.get("degraded_organs", {})
    active_count = int(rot.get("active_count", 0) or 0)
    expired_count = int(rot.get("expired_count", 0) or 0)
    zero_rot = active_count == 0
    status = "ok" if zero_rot else "degraded"
    summary = (
        f"zero rot (0 active, {expired_count} expired)"
        if zero_rot
        else f"{active_count} active degraded ({expired_count} expired)"
    )
    return {
        "status": status,
        "active_count": active_count,
        "expired_count": expired_count,
        "zero_rot": zero_rot,
        "summary": summary,
        "source_path": source_path,
    }


def _collect_compounding_scorecard(scorecard: Mapping[str, Any]) -> dict[str, Any]:
    share = scorecard.get("four_system_share", {})
    total_events = int(share.get("total_events", 0) or 0)
    raw_systems = share.get("systems", {})
    systems: dict[str, dict[str, Any]] = {}
    for key in _SYSTEM_KEYS:
        entry = raw_systems.get(key, {}) if isinstance(raw_systems, Mapping) else {}
        systems[key] = {
            "count": int(entry.get("count", 0) or 0),
            "share_pct": float(entry.get("share_pct", 0.0) or 0.0),
        }

    source_paths = share.get("source_paths")
    source_path = (
        str(source_paths[0])
        if isinstance(source_paths, list) and source_paths
        else ".ops/capability_ledger.jsonl"
    )

    if total_events == 0:
        return {
            "status": "unavailable",
            "total_events": 0,
            "systems": systems,
            "summary": "unavailable (0 telemetry events)",
            "source_path": source_path,
        }

    parts = [f"{k}={systems[k]['share_pct']:.0f}%" for k in _SYSTEM_KEYS]
    return {
        "status": "ok",
        "total_events": total_events,
        "systems": systems,
        "summary": f"{total_events} events (" + ", ".join(parts) + ")",
        "source_path": source_path,
    }


def _collect_depot_parity(root: Path) -> dict[str, Any]:
    candidates = (
        root / ".ops" / "depot_parity.json",
        root / ".ops" / "release_parity_mirror.json",
    )
    chosen: Path | None = None
    data: Any = None
    for path in candidates:
        if path.is_file():
            chosen = path
            data = _read_json(path)
            break

    if chosen is None or not isinstance(data, Mapping):
        return {
            "status": "unavailable",
            "in_parity": None,
            "backend": None,
            "summary": "unavailable (no local depot parity receipt)",
            "source_path": _rel_path(candidates[0], root),
        }

    in_parity: bool | None = None
    for key in ("in_parity", "ok", "parity_ok"):
        if key in data:
            in_parity = _coerce_bool(data.get(key))
            if in_parity is not None:
                break

    backend_raw = data.get("backend")
    backend = str(backend_raw) if isinstance(backend_raw, str) and backend_raw.strip() else None

    if in_parity is None:
        return {
            "status": "unavailable",
            "in_parity": None,
            "backend": backend,
            "summary": "unavailable (malformed depot parity receipt)",
            "source_path": _rel_path(chosen, root),
        }

    status = "ok" if in_parity else "degraded"
    backend_tag = f" ({backend})" if backend else ""
    summary = f"in parity{backend_tag}" if in_parity else f"parity drift{backend_tag}"
    return {
        "status": status,
        "in_parity": in_parity,
        "backend": backend,
        "summary": summary,
        "source_path": _rel_path(chosen, root),
    }


def _collect_multiseat(root: Path) -> dict[str, Any]:
    candidates = (
        root / ".ops" / "win_multiseat_research_receipt.json",
        root / ".ops" / "multiseat_status.json",
    )
    chosen: Path | None = None
    data: Any = None
    for path in candidates:
        if path.is_file():
            chosen = path
            data = _read_json(path)
            break

    if chosen is None or not isinstance(data, Mapping):
        return {
            "status": "unavailable",
            "active_seats": None,
            "total_seats": None,
            "summary": "unavailable (no local multiseat receipt)",
            "source_path": _rel_path(candidates[0], root),
        }

    active_seats = _coerce_int(data.get("active_seats"))
    total_seats = _coerce_int(data.get("total_seats"))
    seats = data.get("seats")
    if isinstance(seats, list):
        if total_seats is None:
            total_seats = len(seats)
        if active_seats is None:
            active_seats = sum(
                1
                for seat in seats
                if isinstance(seat, Mapping)
                and (
                    seat.get("active") is True
                    or str(seat.get("status", "")).strip().lower() in ("active", "ok", "online", "ready")
                )
            )

    is_ok = (
        (active_seats is not None and active_seats > 0)
        or (total_seats is not None and total_seats > 0 and active_seats is None)
        or (_coerce_bool(data.get("ok")) is True)
    )
    status = "ok" if is_ok else "degraded"
    if active_seats is not None and total_seats is not None:
        summary = f"{active_seats}/{total_seats} seats active"
    elif active_seats is not None:
        summary = f"{active_seats} seats active"
    elif total_seats is not None:
        summary = f"{total_seats} seats configured"
    else:
        summary = "present" if is_ok else "degraded"

    return {
        "status": status,
        "active_seats": active_seats,
        "total_seats": total_seats,
        "summary": summary,
        "source_path": _rel_path(chosen, root),
    }


def _collect_release_version(root: Path) -> dict[str, Any]:
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8", errors="replace")
            match = _PYPROJECT_VERSION_RE.search(text)
            if match:
                return {
                    "status": "ok",
                    "version": match.group(1),
                    "source_path": _rel_path(pyproject, root),
                }
        except OSError:
            pass

    plugin_json = root / "plugin.json"
    if plugin_json.is_file():
        data = _read_json(plugin_json)
        if isinstance(data, Mapping):
            ver = data.get("version")
            if isinstance(ver, str) and ver.strip():
                return {
                    "status": "ok",
                    "version": ver.strip(),
                    "source_path": _rel_path(plugin_json, root),
                }

    return {
        "status": "unavailable",
        "version": None,
        "source_path": "pyproject.toml",
    }


def collect_organism_hud(
    repo_root: Path | str | None = None,
    *,
    now_utc: datetime | None = None,
) -> OrganismHudSnapshot:
    """Collect the 1-screen Living Organism Executive HUD snapshot."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    now = _utc_now(now_utc)

    scorecard = compute_compounding_scorecard(root, now_utc=now)

    organ_activation_audit = _collect_organ_activation(root, scorecard)
    orphan_sweep_audit = _collect_orphan_sweep(root)
    degraded_organs = _collect_degraded_organs(root, scorecard)
    compounding_scorecard = _collect_compounding_scorecard(scorecard)
    depot_parity = _collect_depot_parity(root)
    multiseat = _collect_multiseat(root)
    release_version = _collect_release_version(root)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return OrganismHudSnapshot(
        schema_version=SCHEMA_VERSION,
        generated_utc=now.isoformat(),
        repo_root=str(root),
        elapsed_ms=elapsed_ms,
        organ_activation_audit=organ_activation_audit,
        orphan_sweep_audit=orphan_sweep_audit,
        degraded_organs=degraded_organs,
        compounding_scorecard=compounding_scorecard,
        depot_parity=depot_parity,
        multiseat=multiseat,
        release_version=release_version,
    )


def _badge(status: str) -> str:
    low = str(status).lower()
    if low == "ok":
        return "[OK]"
    if low == "degraded":
        return "[DEGRADED]"
    return "[UNAVAIL]"


def render_organism_hud(snapshot: OrganismHudSnapshot) -> str:
    """Render a compact 1-screen plain-English terminal HUD (<= 20 lines)."""
    ver = snapshot.release_version.get("version") or "unavailable"
    lines = [
        f"FRACTALPUS LIVING ORGANISM HUD | v{ver} | {snapshot.elapsed_ms:.1f}ms",
        f"Repo: {snapshot.repo_root} | UTC: {snapshot.generated_utc}",
        "-" * 72,
        f"  1. Organ Activation   {_badge(snapshot.organ_activation_audit['status']):<10} {snapshot.organ_activation_audit['summary']}",
        f"  2. Orphan Sweep       {_badge(snapshot.orphan_sweep_audit['status']):<10} {snapshot.orphan_sweep_audit['summary']}",
        f"  3. Degraded Organs    {_badge(snapshot.degraded_organs['status']):<10} {snapshot.degraded_organs['summary']}",
        f"  4. 4-System Scorecard {_badge(snapshot.compounding_scorecard['status']):<10} {snapshot.compounding_scorecard['summary']}",
        f"  5. Depot Parity       {_badge(snapshot.depot_parity['status']):<10} {snapshot.depot_parity['summary']}",
        f"  6. Multiseat          {_badge(snapshot.multiseat['status']):<10} {snapshot.multiseat['summary']}",
        f"  7. Release Version    {_badge(snapshot.release_version['status']):<10} v{ver} ({snapshot.release_version['source_path']})",
        "-" * 72,
    ]
    return "\n".join(lines)
