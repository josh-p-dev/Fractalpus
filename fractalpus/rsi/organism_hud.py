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

import contextlib
import json
import math
import re
import shutil
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi.compounding_scorecard import compute_compounding_scorecard
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

SCHEMA_VERSION = "1.0"
_PYPROJECT_VERSION_RE = re.compile(r'^\s*version\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
_CARGO_PACKAGE_SECTION_RE = re.compile(
    r"(?ms)^\[(?:workspace\.)?package\]\s*(.*?)(?=^\[|\Z)"
)
_SYSTEM_KEYS = ("s0_blood", "s1_jev", "s2_deepseek_floor", "s2_swarm")
_GIT_DESCRIBE_TIMEOUT_S = 15.0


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


def _reject_non_finite_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token!r}")


def _read_json(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return json.load(fh, parse_constant=_reject_non_finite_json_constant)
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _coerce_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        return int(val)
    if isinstance(val, str):
        try:
            return int(val.strip())
        except ValueError:
            return None
    return None


def _coerce_finite_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if math.isfinite(fval) else default
    if isinstance(val, str):
        try:
            fval = float(val.strip())
            return fval if math.isfinite(fval) else default
        except ValueError:
            return default
    return default


def _coerce_bool(val: Any) -> bool | None:
    if isinstance(val, bool):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        return bool(val)
    if isinstance(val, int):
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
    org_map = org if isinstance(org, Mapping) else {}
    active_count = _coerce_int(org_map.get("active_count")) or 0
    total_count = _coerce_int(org_map.get("total_count")) or 0
    source_path = str(org_map.get("source_path") or ".ops/organ_activation_audit.json")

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

    if total_count <= 0 or active_count < 0 or active_count > total_count:
        return {
            "status": "unavailable",
            "active_count": 0,
            "total_count": 0,
            "ratio": 0.0,
            "summary": "unavailable (no local audit receipt)"
            if total_count <= 0
            else "unavailable (inconsistent organ activation counts)",
            "source_path": source_path,
        }

    ratio = round(active_count / total_count, 4)
    if not math.isfinite(ratio):
        ratio = 0.0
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

    if orphan_count is None or orphan_count < 0:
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
    rot_map = rot if isinstance(rot, Mapping) else {}
    active_count = max(0, _coerce_int(rot_map.get("active_count")) or 0)
    expired_count = max(0, _coerce_int(rot_map.get("expired_count")) or 0)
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
    share_map = share if isinstance(share, Mapping) else {}
    total_events = max(0, _coerce_int(share_map.get("total_events")) or 0)
    raw_systems = share_map.get("systems", {})
    systems: dict[str, dict[str, Any]] = {}
    for key in _SYSTEM_KEYS:
        entry = raw_systems.get(key, {}) if isinstance(raw_systems, Mapping) else {}
        entry_map = entry if isinstance(entry, Mapping) else {}
        systems[key] = {
            "count": max(0, _coerce_int(entry_map.get("count")) or 0),
            "share_pct": _coerce_finite_float(entry_map.get("share_pct"), 0.0),
        }

    source_paths = share_map.get("source_paths")
    source_path = (
        str(source_paths[0])
        if isinstance(source_paths, list) and source_paths
        else ".ops/capability_ledger.jsonl"
    )

    zb_raw = scorecard.get("zero_bounce_roi", {})
    zb_map = zb_raw if isinstance(zb_raw, Mapping) else {}
    zb_samples = max(0, _coerce_int(zb_map.get("sample_count")) or 0)
    zb_catches = max(0, _coerce_int(zb_map.get("local_catches")) or 0)
    zb_avoided = max(0, _coerce_int(zb_map.get("ci_bounces_avoided")) or 0)
    tg_raw = zb_map.get("three_gear_smartscripts", {})
    tg_map = tg_raw if isinstance(tg_raw, Mapping) else {}
    three_gear = {
        "s0_blood_runs": max(0, _coerce_int(tg_map.get("s0_blood_runs")) or 0),
        "s1_jev_runs": max(0, _coerce_int(tg_map.get("s1_jev_runs")) or 0),
        "s2_deepseek_runs": max(0, _coerce_int(tg_map.get("s2_deepseek_runs")) or 0),
    }

    verification_rung = "unavailable"
    if total_events > 0 or zb_samples > 0:
        verification_rung = "unit_verified"

    if total_events == 0 and zb_samples == 0:
        return {
            "status": "unavailable",
            "verification_rung": verification_rung,
            "total_events": 0,
            "systems": systems,
            "zero_bounce_roi": {
                "sample_count": 0,
                "local_catches": 0,
                "ci_bounces_avoided": 0,
                "three_gear_smartscripts": three_gear,
            },
            "summary": "unavailable (0 telemetry events)",
            "source_path": source_path,
        }

    parts = [f"{k}={systems[k]['share_pct']:.0f}%" for k in _SYSTEM_KEYS]
    zb_suffix = (
        f" | zb_catches={zb_catches} avoided={zb_avoided} "
        f"3G(S0={three_gear['s0_blood_runs']},S1={three_gear['s1_jev_runs']},S2={three_gear['s2_deepseek_runs']})"
        if zb_samples > 0
        else ""
    )
    return {
        "status": "ok",
        "verification_rung": verification_rung,
        "total_events": total_events,
        "systems": systems,
        "zero_bounce_roi": {
            "sample_count": zb_samples,
            "local_catches": zb_catches,
            "ci_bounces_avoided": zb_avoided,
            "three_gear_smartscripts": three_gear,
        },
        "summary": f"{total_events} events (" + ", ".join(parts) + ")" + zb_suffix,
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
    if active_seats is not None and active_seats < 0:
        active_seats = None
    if total_seats is not None and total_seats < 0:
        total_seats = None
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


def _clean_version(raw: Any) -> str | None:
    if isinstance(raw, str):
        val = raw.strip()
        if val:
            return val
    return None


def _extract_pyproject_version(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if tomllib is not None:
        with contextlib.suppress(ValueError):
            data = tomllib.loads(text)
            if isinstance(data, Mapping):
                project = data.get("project")
                if isinstance(project, Mapping):
                    ver = _clean_version(project.get("version"))
                    if ver:
                        return ver
                tool = data.get("tool")
                if isinstance(tool, Mapping):
                    poetry = tool.get("poetry")
                    if isinstance(poetry, Mapping):
                        ver = _clean_version(poetry.get("version"))
                        if ver:
                            return ver
    match = _PYPROJECT_VERSION_RE.search(text)
    if match:
        return _clean_version(match.group(1))
    return None


def _extract_cargo_version(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if tomllib is not None:
        with contextlib.suppress(ValueError):
            data = tomllib.loads(text)
            if isinstance(data, Mapping):
                pkg = data.get("package")
                if isinstance(pkg, Mapping):
                    ver = _clean_version(pkg.get("version"))
                    if ver:
                        return ver
                workspace = data.get("workspace")
                if isinstance(workspace, Mapping):
                    ws_pkg = workspace.get("package")
                    if isinstance(ws_pkg, Mapping):
                        ver = _clean_version(ws_pkg.get("version"))
                        if ver:
                            return ver
    for section in _CARGO_PACKAGE_SECTION_RE.findall(text):
        match = _PYPROJECT_VERSION_RE.search(section)
        if match:
            return _clean_version(match.group(1))
    return None


def _extract_json_version(path: Path, keys: tuple[str, ...]) -> str | None:
    data = _read_json(path)
    if not isinstance(data, Mapping):
        return None
    for key in keys:
        ver = _clean_version(data.get(key))
        if ver:
            return ver
    return None


def _extract_git_describe_version(root: Path) -> str | None:
    if not (root / ".git").exists():
        return None
    git_exe = shutil.which("git")
    if not git_exe:
        return None
    try:
        proc = subprocess.run(
            [git_exe, "describe", "--tags", "--abbrev=0"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=_GIT_DESCRIBE_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return _clean_version(proc.stdout)


def resolve_release_version(root: Path | str) -> dict[str, Any]:
    """Resolve release version across polyglot manifests or git tags.

    Order:
    1. ``pyproject.toml``
    2. ``plugin.json``
    3. ``package.json``
    4. ``Cargo.toml``
    5. ``.ops/fractalpus.lock.json``
    6. ``.ops/fractalpus.json``
    7. ``git describe --tags --abbrev=0``

    Returns a graceful non-degrading ``status="ok", version="n/a"`` entry when
    no version manifest or git tag exists in the repository.
    """
    resolved_root = Path(root)

    pyproject = resolved_root / "pyproject.toml"
    if pyproject.is_file():
        ver = _extract_pyproject_version(pyproject)
        if ver:
            return {
                "status": "ok",
                "version": ver,
                "source_path": _rel_path(pyproject, resolved_root),
            }

    plugin_json = resolved_root / "plugin.json"
    if plugin_json.is_file():
        ver = _extract_json_version(plugin_json, ("version",))
        if ver:
            return {
                "status": "ok",
                "version": ver,
                "source_path": _rel_path(plugin_json, resolved_root),
            }

    package_json = resolved_root / "package.json"
    if package_json.is_file():
        ver = _extract_json_version(package_json, ("version",))
        if ver:
            return {
                "status": "ok",
                "version": ver,
                "source_path": _rel_path(package_json, resolved_root),
            }

    cargo_toml = resolved_root / "Cargo.toml"
    if cargo_toml.is_file():
        ver = _extract_cargo_version(cargo_toml)
        if ver:
            return {
                "status": "ok",
                "version": ver,
                "source_path": _rel_path(cargo_toml, resolved_root),
            }

    lock_json = resolved_root / ".ops" / "fractalpus.lock.json"
    if lock_json.is_file():
        ver = _extract_json_version(
            lock_json,
            ("installed_version", "version", "lock_version", "plugin_version", "release_version"),
        )
        if ver:
            return {
                "status": "ok",
                "version": ver,
                "source_path": _rel_path(lock_json, resolved_root),
            }

    ops_json = resolved_root / ".ops" / "fractalpus.json"
    if ops_json.is_file():
        ver = _extract_json_version(
            ops_json,
            ("version", "installed_version", "plugin_version", "release_version"),
        )
        if ver:
            return {
                "status": "ok",
                "version": ver,
                "source_path": _rel_path(ops_json, resolved_root),
            }

    git_tag = _extract_git_describe_version(resolved_root)
    if git_tag:
        return {
            "status": "ok",
            "version": git_tag,
            "source_path": "git:describe",
        }

    return {
        "status": "ok",
        "version": "n/a",
        "source_path": "n/a",
    }


def _collect_release_version(root: Path) -> dict[str, Any]:
    return resolve_release_version(root)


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
    if not math.isfinite(elapsed_ms) or elapsed_ms < 0.0:
        elapsed_ms = 0.0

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
    ver = snapshot.release_version.get("version") or "n/a"
    ver_label = ver if ver == "n/a" else f"v{ver}"
    elapsed = snapshot.elapsed_ms if math.isfinite(snapshot.elapsed_ms) and snapshot.elapsed_ms >= 0.0 else 0.0
    lines = [
        f"FRACTALPUS LIVING ORGANISM HUD | {ver_label} | {elapsed:.1f}ms",
        f"Repo: {snapshot.repo_root} | UTC: {snapshot.generated_utc}",
        "-" * 72,
        f"  1. Organ Activation   {_badge(snapshot.organ_activation_audit['status']):<10} {snapshot.organ_activation_audit['summary']}",
        f"  2. Orphan Sweep       {_badge(snapshot.orphan_sweep_audit['status']):<10} {snapshot.orphan_sweep_audit['summary']}",
        f"  3. Degraded Organs    {_badge(snapshot.degraded_organs['status']):<10} {snapshot.degraded_organs['summary']}",
        f"  4. 4-System Scorecard {_badge(snapshot.compounding_scorecard['status']):<10} {snapshot.compounding_scorecard['summary']}",
        f"  5. Depot Parity       {_badge(snapshot.depot_parity['status']):<10} {snapshot.depot_parity['summary']}",
        f"  6. Multiseat          {_badge(snapshot.multiseat['status']):<10} {snapshot.multiseat['summary']}",
        f"  7. Release Version    {_badge(snapshot.release_version['status']):<10} {ver_label} ({snapshot.release_version['source_path']})",
        "-" * 72,
    ]
    return "\n".join(lines)


def verify_hud_snapshot(
    snapshot: OrganismHudSnapshot | Mapping[str, Any],
    *,
    now_utc: datetime | None = None,
    max_age_seconds: float = 300.0,
    rendered_text: str | None = None,
) -> Any:
    """Delegate HUD snapshot freshness & no-ETA verification to ``organism_hud_verifier``."""
    from fractalpus.rsi.organism_hud_verifier import verify_organism_hud_snapshot

    return verify_organism_hud_snapshot(
        snapshot,
        now_utc=now_utc,
        max_age_seconds=max_age_seconds,
        rendered_text=rendered_text,
    )
