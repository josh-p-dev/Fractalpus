"""Pure-Blood (.blood) conversion coverage scorecard & hot-path retirement gate.

Pure Python 3.10+ stdlib only. Zero hardcoded crate lists, usernames, or
machine-local paths.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".blood-cache",
        "__pycache__",
        "node_modules",
        "target",
        ".venv",
        "venv",
        "neg_compile_test",
        "negative_compile",
    }
)
_WORKSPACE_MEMBER_RE = re.compile(r'members\s*:\s*\[([^\]]*)\]', re.DOTALL)
_QUOTED_STRING_RE = re.compile(r'"([^"]+)"')
_PACKAGE_NAME_RE = re.compile(r'\bname\s*:\s*"([^"]+)"')
_PACKAGE_ENTRY_RE = re.compile(r'\bentry\s*:')
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _normalize_domain_key(raw: str) -> str:
    return _NON_ALNUM_RE.sub("_", str(raw or "").strip().lower()).strip("_")


def _sha256_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(ordered[low], 3)
    frac = rank - low
    return round(ordered[low] + (ordered[high] - ordered[low]) * frac, 3)


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 3)


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    return None


def _parse_package_name(package_blood: Path, fallback_name: str) -> str:
    try:
        text = package_blood.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return fallback_name
    match = _PACKAGE_NAME_RE.search(text)
    if match and match.group(1).strip():
        return match.group(1).strip()
    return fallback_name


def _package_has_entry(package_blood: Path) -> bool:
    """Return True if *package_blood* declares an ``entry:`` field (binary crate)."""
    try:
        text = package_blood.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(_PACKAGE_ENTRY_RE.search(text))


def _workspace_has_compiled_binaries(workspace_root: Path | None) -> bool:
    """Return True if *workspace_root*/target/release contains at least one compiled binary."""
    if workspace_root is None:
        return False
    release_dir = workspace_root / "target" / "release"
    if not release_dir.is_dir():
        return False
    try:
        return any(entry.is_file() for entry in release_dir.iterdir())
    except OSError:
        return False


def _parse_workspace_members(workspace_blood: Path) -> list[str]:
    try:
        text = workspace_blood.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    match = _WORKSPACE_MEMBER_RE.search(text)
    if not match:
        return []
    return [m.strip() for m in _QUOTED_STRING_RE.findall(match.group(1)) if m.strip()]


def _iter_crate_dirs(root: Path) -> list[Path]:
    """Recursively find directories containing ``package.blood`` under *root*."""
    found: list[Path] = []
    if not root.is_dir():
        return found
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        has_pkg = False
        subdirs: list[Path] = []
        for entry in entries:
            if entry.is_file() and entry.name == "package.blood":
                has_pkg = True
            elif entry.is_dir() and entry.name not in _SKIP_DIR_NAMES:
                subdirs.append(entry)
        if has_pkg:
            found.append(current)
        stack.extend(subdirs)
    return found


def _count_blood_files(crate_dir: Path, all_crate_dirs: set[Path]) -> int:
    """Count ``.blood`` files owned by *crate_dir*, excluding nested sub-crates."""
    count = 0
    stack: list[Path] = [crate_dir]
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_file() and entry.suffix == ".blood":
                count += 1
            elif entry.is_dir() and entry.name not in _SKIP_DIR_NAMES:
                resolved = entry.resolve()
                if resolved != crate_dir.resolve() and resolved in all_crate_dirs:
                    continue
                stack.append(entry)
    return count


def _find_crate_binary(
    repo_root: Path,
    workspace_root: Path | None,
    crate_dir: Path,
    crate_name: str,
) -> Path | None:
    """Locate a compiled native binary for *crate_name* if present."""
    stem_candidates = [crate_name, crate_name.replace("-", "_"), crate_name.replace("_", "-")]
    if workspace_root is not None and crate_dir.resolve() == workspace_root.resolve():
        stem_candidates.extend(["fractalpus-native", "fractalpus_native"])
    seen_stems: list[str] = []
    for stem in stem_candidates:
        if stem and stem not in seen_stems:
            seen_stems.append(stem)

    search_dirs: list[Path] = [
        crate_dir / "target" / "release",
        crate_dir / "target" / "debug",
    ]
    if workspace_root is not None:
        search_dirs.extend(
            [
                workspace_root / "target" / "release",
                workspace_root / "target" / "debug",
            ]
        )
    search_dirs.extend(
        [
            repo_root / ".ops" / "native_bin",
            repo_root / ".ops" / "native",
            repo_root / "bin",
        ]
    )

    seen_dirs: set[Path] = set()
    for directory in search_dirs:
        resolved_dir = directory.resolve()
        if resolved_dir in seen_dirs or not directory.is_dir():
            continue
        seen_dirs.add(resolved_dir)
        for stem in seen_stems:
            for ext in (".exe", ""):
                candidate = directory / f"{stem}{ext}"
                if candidate.is_file():
                    return candidate
    return None


def _rel_posix(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        # Never leak raw absolute host paths in serialized reports.
        return path.name


def discover_blood_crates(repo_root: Path | str) -> list[dict[str, Any]]:
    """Dynamically discover all ``.blood`` crates under ``fractalpus-native/`` and ``native/*/``."""
    root = Path(repo_root).resolve()
    ws_root = root / "fractalpus-native"
    discovered: dict[Path, Path | None] = {}

    if ws_root.is_dir():
        ws_file = ws_root / "workspace.blood"
        if ws_file.is_file():
            for member in _parse_workspace_members(ws_file):
                member_dir = (ws_root / member).resolve()
                if member_dir.is_dir():
                    discovered[member_dir] = ws_root
        for crate_dir in _iter_crate_dirs(ws_root):
            discovered.setdefault(crate_dir.resolve(), ws_root)

    native_root = root / "native"
    if native_root.is_dir():
        for crate_dir in _iter_crate_dirs(native_root):
            discovered.setdefault(crate_dir.resolve(), None)

    all_dirs = set(discovered.keys())
    crates: list[dict[str, Any]] = []
    for crate_dir in sorted(all_dirs, key=lambda p: _rel_posix(p, root)):
        ws_parent = discovered[crate_dir]
        pkg_file = crate_dir / "package.blood"
        fallback_name = crate_dir.name
        name = _parse_package_name(pkg_file, fallback_name) if pkg_file.is_file() else fallback_name
        binary = _find_crate_binary(root, ws_parent, crate_dir, name)
        rel_bin = _rel_posix(binary, root) if binary is not None else None
        sha = _sha256_file(binary) if binary is not None else None
        is_library = pkg_file.is_file() and not _package_has_entry(pkg_file)
        compiled = binary is not None or (
            is_library and _workspace_has_compiled_binaries(ws_parent or ws_root)
        )
        crates.append(
            {
                "name": name,
                "relative_path": _rel_posix(crate_dir, root),
                "blood_file_count": _count_blood_files(crate_dir, all_dirs),
                "compiled": compiled,
                "binary_path": rel_bin,
                "binary_sha256": sha,
                "native_cutover_status": "compiled" if compiled else "source_only",
            }
        )
    return crates


def _extract_details(record: dict[str, Any]) -> dict[str, Any]:
    for key in ("detail", "details", "metadata"):
        val = record.get(key)
        if isinstance(val, dict):
            return val
    return {}


def _is_native_blood_event(record: dict[str, Any]) -> bool:
    kind = str(record.get("kind") or "").strip().lower()
    cap_id = str(record.get("capability_id") or "").strip().lower()
    return kind == "native_blood" or cap_id.startswith("native_blood.")


def _load_native_cutover_state(repo_root: Path) -> dict[str, Any]:
    """Read optional circuit-breaker and verdict state under ``.ops/``."""
    ops_dir = repo_root / ".ops"
    open_breakers: dict[str, str] = {}
    breaker_files = [
        ops_dir / "native_circuit_breaker.json",
        ops_dir / "native_cutover" / "circuit_breaker.json",
        ops_dir / "native_cutover" / "native_circuit_breaker.json",
    ]
    breaker_found = False
    for path in breaker_files:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        breaker_found = True
        if not isinstance(data, dict):
            continue
        domains_map = data.get("domains") if isinstance(data.get("domains"), dict) else data
        for domain, state_obj in domains_map.items():
            if not isinstance(state_obj, dict):
                continue
            state_val = str(state_obj.get("state") or "").strip().upper()
            if state_val == "OPEN":
                reason = str(state_obj.get("last_reason") or state_obj.get("reason") or "circuit_open")
                open_breakers[_normalize_domain_key(domain)] = reason

    verdict: dict[str, Any] | None = None
    for path in (
        ops_dir / "native_cutover_verdict.json",
        ops_dir / "native_cutover" / "verdict.json",
    ):
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    verdict = loaded
                    break
            except (OSError, json.JSONDecodeError):
                continue

    return {
        "circuit_breaker_present": breaker_found,
        "open_breakers": open_breakers,
        "verdict_present": verdict is not None,
        "verdict_promoted": verdict.get("promoted") if isinstance(verdict, dict) else None,
    }


def _aggregate_ledger(ledger_path: Path) -> tuple[bool, dict[str, dict[str, Any]], int]:
    """Read terminal ``native_blood`` outcome events without double-counting ``invoked``."""
    if not ledger_path.is_file():
        return False, {}, 0

    buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "total_calls": 0,
            "native_calls": 0,
            "fallback_calls": 0,
            "native_latencies": [],
            "baselines": [],
            "saved_ms_total": 0.0,
            "fallback_reasons": Counter(),
            "consecutive_degraded": 0,
            "rss_savings": [],
            "observed_binary_shas": set(),
            "display_name": "",
        }
    )
    event_count = 0

    try:
        lines = ledger_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False, {}, 0

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or not _is_native_blood_event(record):
            continue

        stage = str(record.get("stage") or record.get("state") or "").strip().lower()
        if stage == "invoked":
            # emit_native_dispatch_ledger emits invoked + effective/degraded; skip invoked.
            continue
        if stage and stage not in ("effective", "degraded"):
            continue

        details = _extract_details(record)
        cap_id = str(record.get("capability_id") or "").strip()
        raw_domain = (
            str(details.get("target") or "").strip()
            or str(details.get("crate") or "").strip()
            or cap_id.removeprefix("native_blood.").strip()
        )
        norm_domain = _normalize_domain_key(raw_domain) or "native"
        bucket = buckets[norm_domain]
        if not bucket["display_name"]:
            bucket["display_name"] = raw_domain or norm_domain

        used_native_val = record.get("used_native")
        if used_native_val is None:
            used_native_val = details.get("used_native")
        if used_native_val is None:
            used_native = stage == "effective"
        else:
            used_native = bool(used_native_val)

        bucket["total_calls"] += 1
        event_count += 1

        baseline = _as_float(details.get("python_baseline_ms"))
        if baseline is not None:
            bucket["baselines"].append(baseline)

        sha = str(details.get("binary_sha256") or "").strip()
        if sha:
            bucket["observed_binary_shas"].add(sha)

        py_rss = _as_float(details.get("python_rss_mb"))
        native_rss = _as_float(details.get("rss_mb"))
        if py_rss is not None and native_rss is not None:
            bucket["rss_savings"].append(py_rss - native_rss)

        if used_native:
            bucket["native_calls"] += 1
            bucket["consecutive_degraded"] = 0
            latency = _as_float(details.get("native_ms"))
            if latency is None:
                latency = _as_float(details.get("elapsed_ms"))
            if latency is not None:
                bucket["native_latencies"].append(latency)
            saved = _as_float(details.get("saved_ms"))
            if saved is not None:
                bucket["saved_ms_total"] += saved
            elif baseline is not None and latency is not None:
                bucket["saved_ms_total"] += baseline - latency
        else:
            bucket["fallback_calls"] += 1
            bucket["consecutive_degraded"] += 1
            reason = str(details.get("fallback_reason") or "fallback_to_python").strip()
            bucket["fallback_reasons"][reason] += 1

    domains: dict[str, dict[str, Any]] = {}
    for norm_domain in sorted(buckets):
        b = buckets[norm_domain]
        total = b["total_calls"]
        native_calls = b["native_calls"]
        fallback_calls = b["fallback_calls"]
        native_mean = _mean(b["native_latencies"])
        baseline_mean = _mean(b["baselines"])
        speedup = (
            round(baseline_mean / native_mean, 3)
            if baseline_mean is not None and native_mean is not None and native_mean > 0
            else None
        )
        rss_savings_mb = _mean(b["rss_savings"]) if b["rss_savings"] else None
        domains[norm_domain] = {
            "domain": b["display_name"] or norm_domain,
            "total_calls": total,
            "native_calls": native_calls,
            "fallback_calls": fallback_calls,
            "native_hit_rate": round(native_calls / total, 4) if total else 0.0,
            "fallback_rate": round(fallback_calls / total, 4) if total else 0.0,
            "native_latency_ms": {
                "p50_ms": _percentile(b["native_latencies"], 50.0),
                "p95_ms": _percentile(b["native_latencies"], 95.0),
                "mean_ms": native_mean,
                "count": len(b["native_latencies"]),
            },
            "python_baseline_ms": {
                "mean_ms": baseline_mean,
                "count": len(b["baselines"]),
            },
            "speedup_factor": speedup,
            "total_saved_ms": round(b["saved_ms_total"], 3),
            "fallback_reasons": dict(sorted(b["fallback_reasons"].items())),
            "consecutive_degraded": b["consecutive_degraded"],
            "rss_savings_mb": rss_savings_mb,
            "observed_binary_sha256s": sorted(b["observed_binary_shas"]),
        }

    return True, domains, event_count


def audit_blood_conversion(
    repo_root: Path | str,
    *,
    ledger_path: Path | str | None = None,
    max_fallback_rate: float = 0.10,
    max_consecutive_degraded: int = 3,
) -> dict[str, Any]:
    """Audit `.blood` crate compilation coverage, live native telemetry, and regressions."""
    root = Path(repo_root).resolve()
    eff_ledger = Path(ledger_path).resolve() if ledger_path is not None else root / ".ops" / "capability_ledger.jsonl"

    crates = discover_blood_crates(root)
    ledger_present, domains, terminal_events = _aggregate_ledger(eff_ledger)
    cutover_state = _load_native_cutover_state(root)

    regressions: list[dict[str, Any]] = []
    regressed_domains: set[str] = set()

    for norm_domain, metrics in domains.items():
        if metrics["fallback_rate"] > max_fallback_rate:
            regressed_domains.add(norm_domain)
            regressions.append(
                {
                    "domain": metrics["domain"],
                    "kind": "high_fallback_rate",
                    "severity": "error",
                    "message": (
                        f"Domain '{metrics['domain']}' fallback rate "
                        f"{metrics['fallback_rate']:.2%} exceeds threshold {max_fallback_rate:.2%}."
                    ),
                    "metrics": {
                        "fallback_rate": metrics["fallback_rate"],
                        "threshold": max_fallback_rate,
                        "fallback_calls": metrics["fallback_calls"],
                        "total_calls": metrics["total_calls"],
                    },
                }
            )
        if metrics["consecutive_degraded"] >= max_consecutive_degraded:
            regressed_domains.add(norm_domain)
            regressions.append(
                {
                    "domain": metrics["domain"],
                    "kind": "consecutive_degraded",
                    "severity": "error",
                    "message": (
                        f"Domain '{metrics['domain']}' has {metrics['consecutive_degraded']} "
                        f"consecutive degraded executions (threshold {max_consecutive_degraded})."
                    ),
                    "metrics": {
                        "consecutive_degraded": metrics["consecutive_degraded"],
                        "threshold": max_consecutive_degraded,
                    },
                }
            )

    for norm_domain, reason in sorted(cutover_state["open_breakers"].items()):
        regressed_domains.add(norm_domain)
        regressions.append(
            {
                "domain": norm_domain,
                "kind": "circuit_breaker_open",
                "severity": "error",
                "message": f"Native circuit breaker is OPEN for domain '{norm_domain}' ({reason}).",
                "metrics": {"reason": reason},
            }
        )

    for crate in crates:
        norm_name = _normalize_domain_key(crate["name"])
        if norm_name in regressed_domains:
            crate["native_cutover_status"] = "degraded"
        elif norm_name in domains and domains[norm_name]["native_calls"] > 0:
            crate["native_cutover_status"] = "active_native"

    total_crates = len(crates)
    compiled_crates = sum(1 for c in crates if c["compiled"])
    active_native_crates = sum(1 for c in crates if c["native_cutover_status"] == "active_native")
    degraded_crates = sum(1 for c in crates if c["native_cutover_status"] == "degraded")

    total_calls = sum(int(m["total_calls"]) for m in domains.values())
    total_native_calls = sum(int(m["native_calls"]) for m in domains.values())
    total_fallback_calls = sum(int(m["fallback_calls"]) for m in domains.values())
    if ledger_present and total_calls > 0:
        python_fallback_ratio: float | None = round(total_fallback_calls / total_calls, 4)
        fallback_ratio_status = "measured"
    else:
        python_fallback_ratio = None
        fallback_ratio_status = "unmeasured"

    return {
        "schema_version": "1.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "repo_root": _rel_posix(root, root),
        "ledger_path": _rel_posix(eff_ledger, root),
        "ledger_present": ledger_present,
        "terminal_event_count": terminal_events,
        "summary": {
            "total_crates": total_crates,
            "compiled_crates": compiled_crates,
            "source_only_crates": total_crates - compiled_crates,
            "active_native_crates": active_native_crates,
            "degraded_crates": degraded_crates,
            "compilation_coverage_ratio": round(compiled_crates / total_crates, 4) if total_crates else 0.0,
            "total_calls": total_calls,
            "total_native_calls": total_native_calls,
            "total_fallback_calls": total_fallback_calls,
            "python_fallback_ratio": python_fallback_ratio,
            "fallback_ratio_status": fallback_ratio_status,
        },
        "crates": crates,
        "domains": domains,
        "cutover_state": cutover_state,
        "thresholds": {
            "max_fallback_rate": max_fallback_rate,
            "max_consecutive_degraded": max_consecutive_degraded,
        },
        "regressions": regressions,
        "gate_passed": len(regressions) == 0,
    }


def pair_blood_coverage_with_scaling(
    audit_report: Mapping[str, Any],
    scaling_receipt: Mapping[str, Any],
) -> dict[str, Any]:
    """Pair a Blood S0 conversion audit report with a superlinear scaling receipt."""
    raw_summary = audit_report.get("summary")
    summary: Mapping[str, Any] = raw_summary if isinstance(raw_summary, Mapping) else {}

    raw_domains = audit_report.get("domains")
    domains: Mapping[str, Any] = raw_domains if isinstance(raw_domains, Mapping) else {}

    total_native_calls = 0
    total_calls = 0
    speedups: list[float] = []
    rss_savings: list[float] = []

    for metrics in domains.values():
        if not isinstance(metrics, Mapping):
            continue
        total_native_calls += int(metrics.get("native_calls") or 0)
        total_calls += int(metrics.get("total_calls") or 0)
        sf = _as_float(metrics.get("speedup_factor"))
        if sf is not None:
            speedups.append(sf)
        rss = _as_float(metrics.get("rss_savings_mb"))
        if rss is not None:
            rss_savings.append(rss)

    active_native_hit_rate = round(total_native_calls / total_calls, 4) if total_calls > 0 else 0.0
    mean_speedup_factor = _mean(speedups)
    mean_rss_savings_mb = _mean(rss_savings)
    gate_passed = bool(audit_report.get("gate_passed", False))

    raw_verdict = scaling_receipt.get("verdict")
    verdict: Mapping[str, Any] = raw_verdict if isinstance(raw_verdict, Mapping) else {}
    verdict_passed = bool(verdict.get("passed", False))

    raw_headroom = scaling_receipt.get("headroom_curve")
    headroom: Mapping[str, Any] = raw_headroom if isinstance(raw_headroom, Mapping) else {}

    scaling_tier = str(scaling_receipt.get("verification_tier") or "unit_verified")
    blood_ledger_live = (
        bool(audit_report.get("ledger_present", False))
        and int(audit_report.get("terminal_event_count", 0)) > 0
    )
    combined_verification_tier = (
        "live_verified" if scaling_tier == "live_verified" and blood_ledger_live else "unit_verified"
    )

    return {
        "schema_version": "1.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "verification_tier": combined_verification_tier,
        "honesty_breakdown": {
            "scaling_verification_tier": scaling_tier,
            "blood_ledger_live": blood_ledger_live,
        },
        "blood_coverage": {
            "total_crates": int(summary.get("total_crates", 0)),
            "compiled_crates": int(summary.get("compiled_crates", 0)),
            "active_native_crates": int(summary.get("active_native_crates", 0)),
            "degraded_crates": int(summary.get("degraded_crates", 0)),
            "compilation_coverage_ratio": float(summary.get("compilation_coverage_ratio", 0.0)),
            "active_native_hit_rate": active_native_hit_rate,
            "mean_speedup_factor": mean_speedup_factor,
            "mean_rss_savings_mb": mean_rss_savings_mb,
            "gate_passed": gate_passed,
        },
        "scaling_summary": {
            "passed": verdict_passed,
            "peak_seats": verdict.get("peak_seats"),
            "hit_rate_gain": verdict.get("hit_rate_gain"),
            "cost_reduction_ratio": verdict.get("cost_reduction_ratio"),
            "state_age_delta_ms": verdict.get("state_age_delta_ms"),
            "sustainable_seats": headroom.get("sustainable_seats"),
            "limiting_resource": headroom.get("limiting_resource"),
            "snapshot_sha256": scaling_receipt.get("snapshot_sha256"),
        },
        "paired_ok": bool(gate_passed and verdict_passed),
    }


def _as_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return max(value, 0)
    if isinstance(value, float) and math.isfinite(value) and value >= 0:
        return int(value)
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError:
            return 0
        return max(parsed, 0)
    return 0


def summarize_blood_s0_conversion(audit_report: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deterministic, JSON-serializable summary of a Blood S0 audit report.

    Fail-closed: returns ``None`` for ratios when denominator is zero or inputs
    are missing, and never raises on malformed domain/summary entries.
    """
    raw_summary = audit_report.get("summary")
    summary: Mapping[str, Any] = raw_summary if isinstance(raw_summary, Mapping) else {}

    raw_domains = audit_report.get("domains")
    domains: Mapping[str, Any] = raw_domains if isinstance(raw_domains, Mapping) else {}

    total_crates = _as_nonneg_int(summary.get("total_crates"))
    compiled_crates = _as_nonneg_int(summary.get("compiled_crates"))
    active_native_crates = _as_nonneg_int(summary.get("active_native_crates"))
    degraded_crates = _as_nonneg_int(summary.get("degraded_crates"))
    compilation_coverage_ratio: float | None = (
        round(compiled_crates / total_crates, 4) if total_crates > 0 else None
    )

    total_native_calls = 0
    total_fallback_calls = 0
    total_calls = 0
    for metrics in domains.values():
        if not isinstance(metrics, Mapping):
            continue
        total_native_calls += _as_nonneg_int(metrics.get("native_calls"))
        total_fallback_calls += _as_nonneg_int(metrics.get("fallback_calls"))
        total_calls += _as_nonneg_int(metrics.get("total_calls"))

    counts_consistent = (total_native_calls + total_fallback_calls) == total_calls
    if total_calls > 0 and counts_consistent:
        active_native_hit_rate: float | None = round(total_native_calls / total_calls, 4)
        python_fallback_ratio: float | None = round(total_fallback_calls / total_calls, 4)
        fallback_ratio_status = "measured"
    elif total_calls > 0:
        active_native_hit_rate = None
        python_fallback_ratio = None
        fallback_ratio_status = "inconsistent"
    else:
        active_native_hit_rate = None
        python_fallback_ratio = None
        fallback_ratio_status = "unmeasured"

    ledger_present = bool(audit_report.get("ledger_present", False))
    terminal_event_count = _as_nonneg_int(audit_report.get("terminal_event_count"))
    gate_passed = bool(audit_report.get("gate_passed", False))

    has_crates = total_crates > 0
    has_ledger_events = ledger_present and terminal_event_count > 0
    if has_crates and has_ledger_events:
        data_status = "complete"
    elif has_crates or has_ledger_events:
        data_status = "partial"
    else:
        data_status = "missing"

    return {
        "total_crates": total_crates,
        "compiled_crates": compiled_crates,
        "active_native_crates": active_native_crates,
        "degraded_crates": degraded_crates,
        "compilation_coverage_ratio": compilation_coverage_ratio,
        "active_native_hit_rate": active_native_hit_rate,
        "python_fallback_ratio": python_fallback_ratio,
        "fallback_ratio_status": fallback_ratio_status,
        "counts_consistent": counts_consistent,
        "total_calls": total_calls,
        "total_native_calls": total_native_calls,
        "total_fallback_calls": total_fallback_calls,
        "ledger_present": ledger_present,
        "terminal_event_count": terminal_event_count,
        "gate_passed": gate_passed,
        "data_status": data_status,
    }


__all__ = [
    "audit_blood_conversion",
    "discover_blood_crates",
    "pair_blood_coverage_with_scaling",
    "summarize_blood_s0_conversion",
]
