"""Runtime Organ-Wiring & Live-Activation Audit for Fractalpus (Rev 32).

Pure Python 3.10+ stdlib-only module (``python -I`` safe, zero external deps,
zero secret reads — never reads or logs ``JEV_API_KEY``).

Thin runner/facade over the cellular registry package ``fractalpus.organ_probes``.
Evaluates registered Fractalpus organs across 4 activation levels:
  - L1: Shipped & active config defaults are ON (not shadow/disabled/bypassed).
  - L2: Zero-flag runtime execution invokes the organ without manual flags.
  - L3: Clean downstream ``fractalpus init`` in an isolated temp repo activates it.
  - L4: Live ``.ops/`` receipts confirm real execution on mature repos.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, Sequence

from .organ_probes import (
    discover_organ_probes,  # noqa: F401
    get_organ_probe_registry,
    get_organs_registry,
    register_organ_probe,  # noqa: F401
)
from .organ_probes._common import (
    FAILING_VERDICTS,
    STRICT_FAILING_VERDICTS,
    STRICT_LIVE_FAILING_VERDICTS,
    VERDICTS,
    OrganProbeContext,
    _DEMOTING_TARGETS,  # noqa: F401
    _DISABLED_MODES,  # noqa: F401
    _L1_DEMOTING_OVERRIDE_ROLES,  # noqa: F401
    _L2_DEMOTING_OVERRIDE_ROLES,  # noqa: F401
    _REV32_MAX_DEFAULT_RED_TURNS,  # noqa: F401
    _REV32_MAX_DEFAULT_YELLOW_TURNS,  # noqa: F401
    _REV32_MAX_L0_RED_TURNS,  # noqa: F401
    _REV32_MAX_L0_YELLOW_TURNS,  # noqa: F401
    _REV32_MAX_PCP_COMPACTIONS,  # noqa: F401
    _REV32_MAX_RED_COMPACTIONS,  # noqa: F401
    _REV32_MAX_RED_STEPS,  # noqa: F401
    _REV32_MAX_YELLOW_STEPS,  # noqa: F401
    _SAFETY_RAIL_KEYS,  # noqa: F401
    _VERDICT_PRECEDENCE,  # noqa: F401
    _code_root,  # noqa: F401
    _deep_merge,  # noqa: F401
    _default_remediation,  # noqa: F401
    _ensure_import_path,  # noqa: F401
    _find_repo_file,  # noqa: F401
    _has_nonempty_match,  # noqa: F401
    _has_prior_wave_receipts,
    _is_low_tier_model,  # noqa: F401
    _is_nonempty_file,  # noqa: F401
    _l3_level_from_shared,  # noqa: F401
    _load_configs,
    _make_level,  # noqa: F401
    _package_root,
    _pick_higher_verdict,  # noqa: F401
    _read_json_safe,  # noqa: F401
    _resolve_repo_root,
    _rm_readonly_handler,  # noqa: F401
    _rollup_organ,  # noqa: F401
    _run_shared_downstream_init,
    _safe_rmtree,  # noqa: F401
    _syntax_check_file,  # noqa: F401
)

SCHEMA_VERSION: str = "1.0"

ORGANS_REGISTRY: tuple[dict[str, Any], ...] = get_organs_registry()
_ORGANS_BY_ID: dict[str, dict[str, Any]] = {spec["id"]: spec for spec in ORGANS_REGISTRY}


# ---------------------------------------------------------------------------
# Backwards-compatible thin wrappers (lazy cell imports)
# ---------------------------------------------------------------------------

def _inspect_auto_transmission_cfg(
    cfg: dict[str, Any],
    label: str,
) -> tuple[list[str], list[str], dict[str, int]]:
    from .organ_probes.auto_transmission import (
        _inspect_auto_transmission_cfg as _impl,
    )

    return _impl(cfg, label)


def _check_shift_budgets(cfg: dict[str, Any], label: str) -> list[str]:
    from .organ_probes.holdout_arena_shift_budgets import (
        _check_shift_budgets as _impl,
    )

    return _impl(cfg, label)


def _audit_auto_transmission(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    shipped_cfg: dict[str, Any],
    active_cfg: dict[str, Any],
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
    config_override: dict[str, Any] | None,
) -> dict[str, Any]:
    from .organ_probes.auto_transmission import audit_auto_transmission

    return audit_auto_transmission(
        OrganProbeContext(
            spec=spec,
            repo_root=repo_root,
            package_root=package_root,
            shipped_cfg=shipped_cfg,
            active_cfg=active_cfg,
            init_res=init_res,
            has_prior_waves=has_prior_waves,
            config_override=config_override,
        )
    )


def _audit_ghost_hands_cul(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    shipped_cfg: dict[str, Any],
    active_cfg: dict[str, Any],
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    from .organ_probes.ghost_hands_cul import audit_ghost_hands_cul

    return audit_ghost_hands_cul(
        OrganProbeContext(
            spec=spec,
            repo_root=repo_root,
            package_root=package_root,
            shipped_cfg=shipped_cfg,
            active_cfg=active_cfg,
            init_res=init_res,
            has_prior_waves=has_prior_waves,
        )
    )


def _audit_budget_ledger_privacy(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    shipped_cfg: dict[str, Any],
    active_cfg: dict[str, Any],
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    from .organ_probes.budget_ledger_privacy import audit_budget_ledger_privacy

    return audit_budget_ledger_privacy(
        OrganProbeContext(
            spec=spec,
            repo_root=repo_root,
            package_root=package_root,
            shipped_cfg=shipped_cfg,
            active_cfg=active_cfg,
            init_res=init_res,
            has_prior_waves=has_prior_waves,
        )
    )


def _audit_specialization_overlays(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    from .organ_probes.specialization_overlays import audit_specialization_overlays

    return audit_specialization_overlays(
        OrganProbeContext(
            spec=spec,
            repo_root=repo_root,
            package_root=package_root,
            shipped_cfg={},
            active_cfg={},
            init_res=init_res,
            has_prior_waves=has_prior_waves,
        )
    )


def _audit_portals_skill_reflexes(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    from .organ_probes.portals_skill_reflexes import audit_portals_skill_reflexes

    return audit_portals_skill_reflexes(
        OrganProbeContext(
            spec=spec,
            repo_root=repo_root,
            package_root=package_root,
            shipped_cfg={},
            active_cfg={},
            init_res=init_res,
            has_prior_waves=has_prior_waves,
        )
    )


def _audit_exorcist(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    from .organ_probes.exorcist import audit_exorcist

    return audit_exorcist(
        OrganProbeContext(
            spec=spec,
            repo_root=repo_root,
            package_root=package_root,
            shipped_cfg={},
            active_cfg={},
            init_res=init_res,
            has_prior_waves=has_prior_waves,
        )
    )


def _audit_smartscripts_cerebellum(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    from .organ_probes.smartscripts_cerebellum import audit_smartscripts_cerebellum

    return audit_smartscripts_cerebellum(
        OrganProbeContext(
            spec=spec,
            repo_root=repo_root,
            package_root=package_root,
            shipped_cfg={},
            active_cfg={},
            init_res=init_res,
            has_prior_waves=has_prior_waves,
        )
    )


def _audit_immune_guards_living_docs(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    from .organ_probes.immune_guards_living_docs import audit_immune_guards_living_docs

    return audit_immune_guards_living_docs(
        OrganProbeContext(
            spec=spec,
            repo_root=repo_root,
            package_root=package_root,
            shipped_cfg={},
            active_cfg={},
            init_res=init_res,
            has_prior_waves=has_prior_waves,
        )
    )


def _audit_holdout_arena_shift_budgets(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    shipped_cfg: dict[str, Any],
    active_cfg: dict[str, Any],
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    from .organ_probes.holdout_arena_shift_budgets import (
        audit_holdout_arena_shift_budgets,
    )

    return audit_holdout_arena_shift_budgets(
        OrganProbeContext(
            spec=spec,
            repo_root=repo_root,
            package_root=package_root,
            shipped_cfg=shipped_cfg,
            active_cfg=active_cfg,
            init_res=init_res,
            has_prior_waves=has_prior_waves,
        )
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _resolve_default_repo_root(repo_root: Path | str | None) -> Path:
    """Resolve target repo root: explicit ``--repo`` > repo-like ``cwd`` > package root."""
    if repo_root is not None:
        return Path(repo_root).resolve()
    cwd = Path.cwd().resolve()
    if (cwd / ".git").exists() or (cwd / ".ops").is_dir() or (cwd / "AGENTS.md").is_file():
        return cwd
    return _resolve_repo_root(None)


def run_organ_activation_audit(
    repo_root: Path | str | None = None,
    *,
    strict: bool = False,
    strict_live: bool = False,
    include_downstream_init: bool = True,
    organ_ids: Sequence[str] | None = None,
    config_override: dict[str, Any] | None = None,
    shipped_config_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the 4-level Runtime Organ-Wiring & Live-Activation Audit."""
    t0 = time.perf_counter()
    pkg_root = _package_root()
    root = _resolve_default_repo_root(repo_root)

    shipped_cfg, active_cfg, _sources = _load_configs(
        root,
        pkg_root,
        config_override,
        shipped_config_override,
    )
    has_prior_waves = _has_prior_wave_receipts(root)

    registry = get_organ_probe_registry()
    by_id = {rec["id"]: rec for rec in registry}

    if organ_ids is not None:
        selected_ids = list(organ_ids)
        unknown = [oid for oid in selected_ids if oid not in by_id]
        if unknown:
            raise ValueError(f"Unknown organ id(s): {', '.join(unknown)}")
        records = tuple(by_id[oid] for oid in selected_ids)
    else:
        records = registry

    init_res: dict[str, Any] | None = None
    if include_downstream_init:
        init_res = _run_shared_downstream_init(pkg_root)

    def _run_probe(rec: dict[str, Any]) -> dict[str, Any]:
        spec = {
            "id": rec["id"],
            "name": rec["name"],
            "required": rec["required"],
            "optional_until_merged": rec["optional_until_merged"],
        }
        return rec["audit_fn"](
            OrganProbeContext(
                spec=spec,
                repo_root=root,
                package_root=pkg_root,
                shipped_cfg=shipped_cfg,
                active_cfg=active_cfg,
                init_res=init_res,
                has_prior_waves=has_prior_waves,
                config_override=config_override,
            )
        )

    organs = [_run_probe(rec) for rec in records]

    counts = {v.lower(): 0 for v in VERDICTS}
    fail_set = (
        STRICT_LIVE_FAILING_VERDICTS
        if strict_live
        else (STRICT_FAILING_VERDICTS if strict else FAILING_VERDICTS)
    )
    failing_organs: list[str] = []

    for o in organs:
        verdict = o["verdict"]
        key = verdict.lower()
        if key in counts:
            counts[key] += 1
        if verdict in fail_set:
            failing_organs.append(o["id"])

    ok = len(failing_organs) == 0
    exit_code = 0 if ok else 1
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "schema_version": SCHEMA_VERSION,
        "command": "fractalpus.organ_activation_audit",
        "repo_root": str(root),
        "ok": ok,
        "strict": bool(strict),
        "strict_live": bool(strict_live),
        "exit_code": exit_code,
        "elapsed_ms": elapsed_ms,
        "summary": {
            "total": len(organs),
            "active_live": counts["active_live"],
            "active_default": counts["active_default"],
            "shadow_only": counts["shadow_only"],
            "flag_gated": counts["flag_gated"],
            "bypassed": counts["bypassed"],
            "half_wired": counts["half_wired"],
            "cli_only_shelfware": counts["cli_only_shelfware"],
            "unit_only_unwired": counts["unit_only_unwired"],
            "dormant": counts["dormant"],
            "optional_unmerged": counts["optional_unmerged"],
            "failing": len(failing_organs),
        },
        "failing_organs": failing_organs,
        "organs": organs,
    }


def format_human(report: dict[str, Any]) -> str:
    """Render a human-readable summary of an organ activation audit report."""
    s = report.get("summary", {})
    status = "OK" if report.get("ok") else "FAIL"
    lines = [
        f"Organ Activation Audit: {status} (exit_code={report.get('exit_code')}, "
        f"elapsed={report.get('elapsed_ms')}ms)",
        f"Repo: {report.get('repo_root')}",
        (
            f"Summary: total={s.get('total', 0)} active_live={s.get('active_live', 0)} "
            f"active_default={s.get('active_default', 0)} shadow_only={s.get('shadow_only', 0)} "
            f"flag_gated={s.get('flag_gated', 0)} bypassed={s.get('bypassed', 0)} "
            f"half_wired={s.get('half_wired', 0)} cli_only_shelfware={s.get('cli_only_shelfware', 0)} "
            f"unit_only_unwired={s.get('unit_only_unwired', 0)} dormant={s.get('dormant', 0)} "
            f"optional_unmerged={s.get('optional_unmerged', 0)} failing={s.get('failing', 0)}"
        ),
        "",
    ]
    for o in report.get("organs", []):
        verdict = o.get("verdict", "")
        lines.append(f"  [{verdict:<18}] {o.get('id')} — {o.get('name')}")
        reason = o.get("reason")
        if reason and verdict != "ACTIVE_LIVE":
            lines.append(f"      reason: {reason}")
        remediation = o.get("remediation")
        if remediation:
            lines.append(f"      fix:    {remediation}")
    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.organ_activation_audit",
        description="Runtime Organ-Wiring & Live-Activation Audit (Rev 32).",
    )
    parser.add_argument("--repo", dest="repo", default=None, help="Target repository root path.")
    parser.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Fail on any organ in STRICT_FAILING_VERDICTS "
            "(including CLI_ONLY_SHELFWARE and UNIT_ONLY_UNWIRED)."
        ),
    )
    parser.add_argument(
        "--strict-live",
        dest="strict_live",
        action="store_true",
        help="Fail on FAILING_VERDICTS and also DORMANT organs.",
    )
    parser.add_argument(
        "--no-init",
        dest="no_init",
        action="store_true",
        help="Skip isolated downstream `fractalpus init` check (L3).",
    )
    parser.add_argument(
        "--organ",
        dest="organs",
        action="append",
        default=None,
        help="Limit audit to specific organ ID(s); may be repeated.",
    )
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    report = run_organ_activation_audit(
        repo_root=args.repo,
        strict=args.strict,
        strict_live=args.strict_live,
        include_downstream_init=not args.no_init,
        organ_ids=args.organs,
    )
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_human(report))
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
