"""Organ probe cell: Emergent Specialization Overlays & Cracked Squads."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _code_root,
    _find_repo_file,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
)
from .live_receipt_validator import validate_live_jsonl_receipt


def _is_live_shift_injection_receipt(record: dict[str, Any]) -> bool:
    """Return True iff a specialization JSONL record reflects live overlay injection."""
    if record.get("overlay_applied") is True:
        return True
    raw_score = record.get("causal_synergy_score")
    if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
        return float(raw_score) > 0.0
    return False


def inspect_live_pcp_cards(
    repo_root: Path | None = None,
    *,
    card_paths: list[Path] | tuple[Path, ...] | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Inspect recent ``pcp_card.json`` files for real overlay injection & firewall rejections."""
    import json

    candidates: list[Path] = []
    if card_paths is not None:
        candidates = [Path(p) for p in card_paths if Path(p).is_file()]
    elif repo_root is not None:
        shifts_dir = Path(repo_root) / ".ops" / "shifts"
        if shifts_dir.is_dir():
            found = sorted(
                shifts_dir.rglob("pcp_card.json"),
                key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
                reverse=True,
            )
            candidates = found[: max(1, int(limit))]

    total = len(candidates)
    injected = 0
    rejected = 0
    parse_errors = 0
    for cp in candidates:
        try:
            data = json.loads(cp.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            parse_errors += 1
            continue
        if not isinstance(data, dict):
            parse_errors += 1
            continue
        sr = data.get("selection_receipt") if isinstance(data.get("selection_receipt"), dict) else {}
        oid = str(sr.get("overlay_id") or data.get("auto_overlay_id") or data.get("overlay_id") or "").strip()
        if oid:
            injected += 1
        if data.get("overlay_firewall_rejected") or sr.get("overlay_firewall_rejected"):
            rejected += 1

    if total == 0:
        status = "no_cards"
        healthy = True
    elif injected == 0:
        status = "degraded"
        healthy = False
    else:
        status = "healthy"
        healthy = True

    return {
        "cards_inspected": total,
        "overlay_injected": injected,
        "overlay_firewall_rejected": rejected,
        "parse_errors": parse_errors,
        "injection_rate": round(injected / total, 4) if total > 0 else None,
        "status": status,
        "healthy": healthy,
    }


def _run_specialization_runtime_smoke() -> tuple[bool, str, dict[str, Any]]:
    """Execute a real zero-flag specialization_selector runtime smoke check."""
    t0 = time.perf_counter()
    try:
        from fractalpus.specialization_selector import (
            infer_task_family,
            list_builtin_archetypes,
        )
    except Exception as exc:
        return False, f"Failed to import fractalpus.specialization_selector: {exc}", {"error": str(exc)}

    try:
        archetypes = list_builtin_archetypes()
        family = infer_task_family("fix python test failure")
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        ok = len(archetypes) >= 1 and isinstance(family, str) and bool(family)
        evidence: dict[str, Any] = {
            "runtime_smoke": "specialization_selector.list_builtin_archetypes + infer_task_family",
            "builtin_archetypes_count": len(archetypes),
            "inferred_task_family": family,
            "elapsed_ms": elapsed_ms,
        }
        if not ok:
            return False, "specialization_selector runtime smoke assertions failed.", evidence
        return (
            True,
            f"specialization_selector zero-flag runtime smoke passed ({len(archetypes)} archetypes, family={family!r} in {elapsed_ms}ms).",
            evidence,
        )
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return False, f"specialization_selector runtime smoke raised {type(exc).__name__}: {exc}", {"error": str(exc), "elapsed_ms": elapsed_ms}


def _find_bus_cells_dir(repo_root: Path, package_root: Path, bus_path: Path | None) -> Path | None:
    """Resolve the ``fractalpus/bus_cells`` directory aligned with ``bus_path`` (if found)."""
    if bus_path is not None:
        sibling = bus_path.parent.parent / "fractalpus" / "bus_cells"
        if sibling.is_dir():
            return sibling
        try:
            in_repo = bus_path.resolve().is_relative_to(repo_root.resolve())
        except OSError:
            in_repo = False
        if in_repo:
            return None
        if bus_path.parent.parent.name == "_plugin_root":
            wheel_cells = bus_path.parent.parent.parent / "bus_cells"
            if wheel_cells.is_dir():
                return wheel_cells
        for root in (package_root, _code_root()):
            candidate = root / "fractalpus" / "bus_cells"
            if candidate.is_dir():
                return candidate
        local_cells = Path(__file__).resolve().parent.parent / "bus_cells"
        return local_cells if local_cells.is_dir() else None
    for root in (repo_root, package_root, _code_root()):
        candidate = root / "fractalpus" / "bus_cells"
        if candidate.is_dir():
            return candidate
    local_cells = Path(__file__).resolve().parent.parent / "bus_cells"
    return local_cells if local_cells.is_dir() else None


def dogfood_specialization_overlays(
    sandbox_root: Path,
    package_root: Path,
    active_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Dogfood specialization_selector archetypes, task family inference, and bus_cells wiring."""
    del active_cfg
    t0 = time.perf_counter()
    try:
        from fractalpus.specialization_selector import (
            infer_task_family,
            list_builtin_archetypes,
        )
    except Exception as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        return {
            "ok": False,
            "detail": f"Failed to import fractalpus.specialization_selector: {exc}",
            "elapsed_ms": elapsed_ms,
            "evidence": {"error": str(exc)},
        }

    try:
        archetypes = list_builtin_archetypes()
        family = infer_task_family("fix python test failure")
        bus_path = _find_repo_file(sandbox_root, package_root, "scripts/org_bus.py")
        bus_cells_dir = _find_bus_cells_dir(sandbox_root, package_root, bus_path)

        referenced_files: list[str] = []
        if bus_path is not None:
            try:
                if "specialization_selector" in bus_path.read_text(encoding="utf-8", errors="replace"):
                    referenced_files.append("scripts/org_bus.py")
            except OSError:
                pass
        if bus_cells_dir is not None:
            for cell_path in sorted(bus_cells_dir.glob("*.py")):
                try:
                    if "specialization_selector" in cell_path.read_text(encoding="utf-8", errors="replace"):
                        referenced_files.append(f"fractalpus/bus_cells/{cell_path.name}")
                except OSError:
                    pass

        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        ok = (
            len(archetypes) >= 1
            and isinstance(family, str)
            and bool(family)
            and bool(referenced_files)
        )
        evidence: dict[str, Any] = {
            "builtin_archetypes_count": len(archetypes),
            "inferred_task_family": family,
            "bus_cells_wired": bool(referenced_files),
            "referenced_files": referenced_files,
        }
        detail = (
            f"specialization_overlays dogfood passed ({len(archetypes)} archetypes, "
            f"family={family!r}, wired={len(referenced_files)} file(s) in {elapsed_ms}ms)."
            if ok
            else "specialization_overlays dogfood assertions failed."
        )
        return {
            "ok": ok,
            "detail": detail,
            "elapsed_ms": elapsed_ms,
            "evidence": evidence,
        }
    except Exception as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        return {
            "ok": False,
            "detail": f"specialization_overlays dogfood raised {type(exc).__name__}: {exc}",
            "elapsed_ms": elapsed_ms,
            "evidence": {"error": str(exc)},
        }


@register_organ_probe(
    id="specialization_overlays",
    name="Emergent Specialization Overlays & Cracked Squads",
    required=True,
    optional_until_merged=False,
    order=40,
    dogfood_fn=dogfood_specialization_overlays,
)
def audit_specialization_overlays(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    sel_path = _find_repo_file(repo_root, package_root, "fractalpus/specialization_selector.py")
    bus_path = _find_repo_file(repo_root, package_root, "scripts/org_bus.py")
    bus_cells_dir = _find_bus_cells_dir(repo_root, package_root, bus_path)

    if sel_path is None:
        l1 = _make_level("fail", "Missing fractalpus/specialization_selector.py.", {})
        l1_verdict: str | None = "HALF_WIRED"
    else:
        l1 = _make_level("pass", "fractalpus/specialization_selector.py present.", {"file": str(sel_path)})
        l1_verdict = None

    l2_verdict: str | None = None
    if sel_path is None or (bus_path is None and bus_cells_dir is None):
        l2_verdict = "HALF_WIRED"
        l2 = _make_level(
            "fail",
            "Missing specialization_selector.py or scripts/org_bus.py (and fractalpus/bus_cells/).",
            {},
        )
    else:
        smoke_ok, smoke_msg, smoke_ev = _run_specialization_runtime_smoke()
        if not smoke_ok:
            l2_verdict = "HALF_WIRED"
            l2 = _make_level("fail", smoke_msg, smoke_ev)
        else:
            scan_targets: list[tuple[str, Path]] = []
            if bus_path is not None:
                scan_targets.append(("scripts/org_bus.py", bus_path))
            if bus_cells_dir is not None:
                for cell_path in sorted(bus_cells_dir.glob("*.py")):
                    scan_targets.append((f"fractalpus/bus_cells/{cell_path.name}", cell_path))

            referenced_files: list[str] = []
            read_errors: list[str] = []
            for label, target_path in scan_targets:
                try:
                    text = target_path.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    read_errors.append(f"{label}: {exc}")
                    continue
                if "specialization_selector" in text:
                    referenced_files.append(label)

            if referenced_files:
                l2 = _make_level(
                    "pass",
                    f"{smoke_msg} Wired into {', '.join(referenced_files)}.",
                    {
                        **smoke_ev,
                        "referenced_in_org_bus": True,
                        "referenced_files": referenced_files,
                    },
                )
            elif read_errors:
                l2_verdict = "HALF_WIRED"
                l2 = _make_level(
                    "fail",
                    f"Could not read org_bus / bus_cells source(s): {'; '.join(read_errors)}",
                    {**smoke_ev, "referenced_in_org_bus": False, "referenced_files": []},
                )
            else:
                l2_verdict = "HALF_WIRED"
                l2 = _make_level(
                    "fail",
                    "specialization_selector is not referenced in scripts/org_bus.py or fractalpus/bus_cells/*.py default launch path.",
                    {**smoke_ev, "referenced_in_org_bus": False, "referenced_files": []},
                )

    l3 = _l3_level_from_shared(init_res)
    spec_dir = repo_root / ".ops" / "specialization"
    active_json_exists = (spec_dir / "active.json").is_file()
    jsonl_files = sorted(spec_dir.glob("*.jsonl")) if spec_dir.is_dir() else []
    receipt_results = [
        validate_live_jsonl_receipt(
            jf,
            predicate=_is_live_shift_injection_receipt,
        )
        for jf in jsonl_files
    ]
    verified_receipts = [r for r in receipt_results if r["live_verified"]]
    spec_hits = [Path(r["path"]).name for r in verified_receipts]
    live_stats = inspect_live_pcp_cards(repo_root)

    if live_stats["cards_inspected"] > 0 and not live_stats["healthy"]:
        l4 = _make_level(
            "fail",
            f"0/{live_stats['cards_inspected']} live pcp_card.json had overlay_id injected "
            f"(firewall_rejected={live_stats['overlay_firewall_rejected']}); degraded.",
            {
                "files": spec_hits,
                "live_pcp_cards": live_stats,
                "live_verified": False,
                "active_json_present": active_json_exists,
                "receipt_validations": receipt_results,
            },
        )
    elif live_stats["cards_inspected"] > 0 and live_stats["healthy"]:
        l4 = _make_level(
            "pass",
            f"Live overlay injection healthy: {live_stats['overlay_injected']}/{live_stats['cards_inspected']} "
            f"pcp_card.json (firewall_rejected={live_stats['overlay_firewall_rejected']}).",
            {
                "files": spec_hits,
                "live_pcp_cards": live_stats,
                "live_verified": True,
                "active_json_present": active_json_exists,
                "receipt_validations": receipt_results,
            },
        )
    elif verified_receipts:
        total_matched = sum(r["matched_records"] for r in verified_receipts)
        l4 = _make_level(
            "pass",
            f"Verified {total_matched} live specialization shift-injection receipt(s) in {', '.join(spec_hits)}.",
            {
                "files": spec_hits,
                "live_pcp_cards": live_stats,
                "live_verified": True,
                "active_json_present": active_json_exists,
                "receipt_validations": receipt_results,
            },
        )
    elif active_json_exists:
        l4 = _make_level(
            "unobserved",
            "active.json is present in .ops/specialization/, but zero live shift-injection receipts were verified.",
            {
                "files": [],
                "live_pcp_cards": live_stats,
                "live_verified": False,
                "active_json_present": True,
                "receipt_validations": receipt_results,
            },
        )
    else:
        l4 = _make_level(
            "unobserved",
            "No verified live .ops/specialization/*.jsonl shift-injection receipts or healthy pcp_card.json files.",
            {
                "files": [],
                "live_pcp_cards": live_stats,
                "live_verified": False,
                "active_json_present": False,
                "receipt_validations": receipt_results,
            },
        )

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_verdict,
        l2_verdict=l2_verdict,
        l3_verdict="HALF_WIRED",
    )
