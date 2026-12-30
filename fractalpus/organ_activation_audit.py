"""Runtime Organ-Wiring & Live-Activation Audit for Fractalpus (Rev 32).

Pure Python 3.10+ stdlib-only module (``python -I`` safe, zero external deps,
zero secret reads — never reads or logs ``JEV_API_KEY``).

Thin runner/facade over the cellular registry package ``fractalpus.organ_probes``.
Evaluates registered Fractalpus organs across these activation levels:
  - L1: Shipped & active config defaults are ON (not shadow/disabled/bypassed).
  - L2: Zero-flag runtime execution invokes the organ without manual flags.
  - L3: Clean downstream ``fractalpus init`` in an isolated temp repo activates it.
  - L4: Live ``.ops/`` receipts confirm real execution on mature repos.
  - L5: Strict audits require live invocations and measured savings.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .effective_work import (
    STATUS_ACTIVE_EFFECTIVE,
    STATUS_ACTIVE_LOW_EFFECT,
    STATUS_INTEGRATION_GAP,
    STATUS_STAGED_DEPENDENCY,
    STATUS_UNREALIZED_POTENTIAL,
    classify_organ_utilization,
    is_live_event,
    observed_savings,
    upsert_integration_backlog,
)
from .organ_probes import (
    discover_organ_probes,  # noqa: F401
    get_organ_probe_registry,
    get_organs_registry,
    register_organ_probe,  # noqa: F401
)
from .organ_probes._common import (
    EFFECTIVE_WORK_FAILING_VERDICTS,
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
from .organ_wiring_bridges import (
    activate_core_organ_bridges,
    run_all_wiring_bridges,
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


def _audit_ghost_hands_probe(
    spec: dict[str, Any],
    repo_root: Path,
    package_root: Path,
    shipped_cfg: dict[str, Any],
    active_cfg: dict[str, Any],
    init_res: dict[str, Any] | None,
    has_prior_waves: bool,
) -> dict[str, Any]:
    from .organ_probes.ghost_hands_probe import audit_ghost_hands

    return audit_ghost_hands(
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
# Effective Work Gate & Ledger Helpers
# ---------------------------------------------------------------------------

def _normalize_organ_id(
    raw_capability_id: Any,
    canonical_ids: set[str],
) -> str | None:
    """Normalize a capability_id to a canonical organ id, or None if unmatched."""
    if not isinstance(raw_capability_id, str):
        return None
    cid = raw_capability_id.strip()
    if not cid:
        return None
    if cid in canonical_ids:
        return cid
    if cid.startswith("organ:"):
        stripped = cid[len("organ:"):].strip()
        if stripped in canonical_ids:
            return stripped
    return None


def summarize_organ_effective_work(
    ops_dir: Path | str,
    *,
    organ_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Read-only summary of per-organ effective work from capability_ledger.jsonl."""
    ops_path = Path(ops_dir)
    ledger_path = ops_path / "capability_ledger.jsonl"

    if organ_ids is not None:
        target_ids = [str(oid) for oid in organ_ids]
    else:
        target_ids = [rec["id"] for rec in get_organ_probe_registry()]
    canonical_set = set(target_ids)

    per_organ: dict[str, dict[str, Any]] = {
        oid: {
            "invoked": 0,
            "effective": 0,
            "effective_with_benefit": 0,
            "measured_benefit": {
                "saved_ms": 0.0,
                "tokens_saved": 0,
                "usd_saved": 0.0,
            },
            "passed": False,
        }
        for oid in target_ids
    }

    total_records = 0
    live_records = 0
    corrupt_lines = 0
    ledger_exists = ledger_path.is_file()

    if ledger_exists:
        try:
            with ledger_path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        corrupt_lines += 1
                        continue
                    if not isinstance(event, dict):
                        corrupt_lines += 1
                        continue

                    total_records += 1
                    if not is_live_event(event):
                        continue
                    live_records += 1

                    organ_id = _normalize_organ_id(
                        event.get("capability_id"),
                        canonical_set,
                    )
                    if organ_id is None:
                        continue

                    state = event.get("state")
                    entry = per_organ[organ_id]
                    if state == "invoked":
                        entry["invoked"] += 1
                    elif state == "effective":
                        entry["effective"] += 1
                        benefit = observed_savings(event)
                        if benefit:
                            entry["effective_with_benefit"] += 1
                            mb = entry["measured_benefit"]
                            if "saved_ms" in benefit:
                                mb["saved_ms"] += benefit["saved_ms"]
                            if "tokens_saved" in benefit:
                                mb["tokens_saved"] += int(benefit["tokens_saved"])
                            if "usd_saved" in benefit:
                                mb["usd_saved"] += benefit["usd_saved"]
        except OSError:
            pass

    passing_organs: list[str] = []
    failing_organs: list[str] = []
    unrealized_potential_organs: list[str] = []
    active_low_effect_organs: list[str] = []
    active_effective_organs: list[str] = []
    for oid in target_ids:
        entry = per_organ[oid]
        passed = bool(
            entry["invoked"] > 0
            and entry["effective"] > 0
            and entry["effective_with_benefit"] > 0
        )
        util = classify_organ_utilization(
            invoked=entry["invoked"],
            effective=entry["effective_with_benefit"],
        )
        entry["passed"] = passed
        entry["utilization_state"] = util["status"]
        entry["recommended_action"] = util["recommended_action"]
        entry["compost_eligible"] = False
        entry["operational_credit"] = 0.0 if entry["invoked"] == 0 else (1.0 if passed else 0.0)
        entry["diagnostic_checks"] = list(util["diagnostic_checks"])
        if util["status"] == STATUS_UNREALIZED_POTENTIAL:
            unrealized_potential_organs.append(oid)
        elif util["status"] == STATUS_ACTIVE_LOW_EFFECT:
            active_low_effect_organs.append(oid)
        else:
            active_effective_organs.append(oid)
        if passed:
            passing_organs.append(oid)
        else:
            failing_organs.append(oid)

    return {
        "ledger_path": str(ledger_path),
        "ledger_exists": ledger_exists,
        "total_records": total_records,
        "live_records": live_records,
        "corrupt_lines": corrupt_lines,
        "passing_organs": passing_organs,
        "failing_organs": failing_organs,
        "unrealized_potential_organs": unrealized_potential_organs,
        "active_low_effect_organs": active_low_effect_organs,
        "active_effective_organs": active_effective_organs,
        "per_organ": per_organ,
    }


def record_organ_effectiveness_wave(
    ops_dir: Path | str,
    audit_report: Mapping[str, Any],
    *,
    wave_id: str,
) -> Path:
    """Append per-organ effectiveness wave records to organ_effectiveness_history.jsonl."""
    from .smartscripts.recorder import atomic_append_jsonl

    history_path = Path(ops_dir) / "consolidation" / "organ_effectiveness_history.jsonl"
    timestamp_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    gate_data = audit_report.get("effective_work_gate")
    per_organ = gate_data.get("per_organ", {}) if isinstance(gate_data, Mapping) else {}
    organs = audit_report.get("organs", [])

    for organ in organs:
        if not isinstance(organ, Mapping):
            continue
        oid = str(organ.get("id", ""))
        if not oid:
            continue
        stats = per_organ.get(oid, {}) if isinstance(per_organ, Mapping) else {}
        mb = stats.get("measured_benefit", {}) if isinstance(stats, Mapping) else {}
        invoked_n = int(stats.get("invoked", 0)) if isinstance(stats, Mapping) else 0
        effective_n = int(stats.get("effective_with_benefit", 0)) if isinstance(stats, Mapping) else 0
        util = classify_organ_utilization(invoked=invoked_n, effective=effective_n)
        record = {
            "schema_version": SCHEMA_VERSION,
            "wave_id": str(wave_id),
            "timestamp_utc": timestamp_utc,
            "organ_id": oid,
            "invoked": invoked_n,
            "effective": effective_n,
            "utilization_state": util["status"],
            "recommended_action": util["recommended_action"],
            "measured_benefit": {
                "saved_ms": float(mb.get("saved_ms", 0.0)) if isinstance(mb, Mapping) else 0.0,
                "tokens_saved": int(mb.get("tokens_saved", 0)) if isinstance(mb, Mapping) else 0,
                "usd_saved": float(mb.get("usd_saved", 0.0)) if isinstance(mb, Mapping) else 0.0,
            },
            "verdict": str(organ.get("verdict", "")),
        }
        atomic_append_jsonl(history_path, record)

    return history_path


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


def _select_organ_records(
    organ_ids: Sequence[str] | None,
) -> tuple[dict[str, Any], ...]:
    """Return discovered organ probe records filtered by optional ``organ_ids``."""
    registry = get_organ_probe_registry()
    if organ_ids is None:
        return registry
    by_id = {rec["id"]: rec for rec in registry}
    selected_ids = list(organ_ids)
    unknown = [oid for oid in selected_ids if oid not in by_id]
    if unknown:
        raise ValueError(f"Unknown organ id(s): {', '.join(unknown)}")
    return tuple(by_id[oid] for oid in selected_ids)


def _setup_dogfood_sandbox(sandbox_root: Path, shipped_cfg: dict[str, Any]) -> Path:
    """Initialize an isolated temp git repo for organ dogfood runs; returns ``.ops`` path."""
    subprocess.run(
        ["git", "init", "-q"],
        cwd=str(sandbox_root),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    ops_dir = sandbox_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(shipped_cfg, indent=2) + "\n",
        encoding="utf-8",
    )
    (sandbox_root / ".gitignore").write_text(
        ".env\n*.local.json\n.ops/captures/\n",
        encoding="utf-8",
    )
    (sandbox_root / "AGENTS.md").write_text(
        "# Fractalpus Sandbox\n",
        encoding="utf-8",
    )
    return ops_dir


def run_organ_activation_audit(
    repo_root: Path | str | None = None,
    *,
    strict: bool = False,
    strict_wiring: bool = False,
    strict_live: bool = False,
    require_effective_work: bool | None = None,
    include_downstream_init: bool = True,
    organ_ids: Sequence[str] | None = None,
    config_override: dict[str, Any] | None = None,
    shipped_config_override: dict[str, Any] | None = None,
    persist_backlog: bool | None = None,
) -> dict[str, Any]:
    """Run the Runtime Organ-Wiring & Live-Activation Audit."""
    t0 = time.perf_counter()
    pkg_root = _package_root()
    root = _resolve_default_repo_root(repo_root)

    shipped_cfg, active_cfg, _sources = _load_configs(
        root,
        pkg_root,
        config_override,
        shipped_config_override,
    )

    records = _select_organ_records(organ_ids)
    selected_organ_ids = [rec["id"] for rec in records]

    is_fractalpus_source_repo = (
        (root / "pyproject.toml").is_file()
        and (root / "fractalpus" / "__init__.py").is_file()
    )
    should_activate_bridges = (
        not strict_wiring
        and is_fractalpus_source_repo
        and organ_ids is None
        and config_override is None
        and shipped_config_override is None
    )

    # Pre-activate core organ bridges on the Fractalpus source repo before L4 probes run.
    bridge_activation_report: dict[str, Any] | None = None
    if should_activate_bridges:
        bridge_activation_report = activate_core_organ_bridges(
            root,
            organ_ids=selected_organ_ids,
        )

    has_prior_waves = _has_prior_wave_receipts(root)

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

    from concurrent.futures import ThreadPoolExecutor

    if len(records) > 1:
        with ThreadPoolExecutor(max_workers=None) as pool:
            organs = list(pool.map(_run_probe, records))
    else:
        organs = [_run_probe(rec) for rec in records]

    # Genuinely exercise the 33-module wiring bridges on every audit run.
    wiring_bridge_report = run_all_wiring_bridges()

    # Read-only EffectiveWorkGate evaluation
    effective_work_summary = summarize_organ_effective_work(
        root / ".ops",
        organ_ids=selected_organ_ids,
    )
    missing_live_organs = [
        oid
        for oid in selected_organ_ids
        if effective_work_summary["per_organ"].get(oid, {}).get("invoked", 0) == 0
    ]
    if missing_live_organs and should_activate_bridges:
        bridge_activation_report = activate_core_organ_bridges(
            root,
            organ_ids=missing_live_organs,
        )
        effective_work_summary = summarize_organ_effective_work(
            root / ".ops",
            organ_ids=selected_organ_ids,
        )
    gate_per_organ = effective_work_summary["per_organ"]

    # The flag can opt a non-strict audit in. It cannot weaken a strict audit.
    gate_enabled = strict or require_effective_work is True
    auto_enabled_reason: str | None = None
    if require_effective_work is True:
        auto_enabled_reason = "explicit_flag"
    elif gate_enabled:
        auto_enabled_reason = "strict"

    for o in organs:
        oid = o["id"]
        if oid in gate_per_organ:
            stats = gate_per_organ[oid]
            invoked_n = int(stats.get("invoked", 0))
            effective_n = int(stats.get("effective", 0))
            effective_benefit_n = int(stats.get("effective_with_benefit", 0))
            util_state = stats["utilization_state"]
            o["utilization_state"] = util_state
            o["invoked"] = invoked_n
            o["effective"] = effective_n
            o["effective_with_benefit"] = effective_benefit_n
            o["status"] = util_state
            # Honesty rail: NEVER report a 0-invocation organ as ACTIVE_LIVE.
            if o.get("verdict") == "ACTIVE_LIVE" and invoked_n == 0:
                o["verdict"] = "DORMANT"
                zero_note = (
                    f"invoked=0, effective={effective_n} [{util_state}]; "
                    "cannot report as ACTIVE_LIVE without live invocations."
                )
                o["reason"] = f"{o.get('reason', '').rstrip('. ')}. {zero_note}".lstrip(". ")
                if not o.get("remediation"):
                    o["remediation"] = (
                        f"Exercise {oid} in live execution so .ops/capability_ledger.jsonl "
                        "records invoked > 0 and verified benefit."
                    )

    gate_failing_organs: list[str] = []
    if gate_enabled:
        for o in organs:
            if o.get("verdict") == "OPTIONAL_UNMERGED":
                continue
            oid = o["id"]
            stats = gate_per_organ[oid]
            invoked = stats["invoked"]
            effective = stats["effective"]
            effective_with_benefit = stats["effective_with_benefit"]
            measured_benefit = stats["measured_benefit"]
            utilization_state = stats["utilization_state"]
            evidence = {
                "invoked": invoked,
                "effective": effective,
                "effective_with_benefit": effective_with_benefit,
                "measured_benefit": measured_benefit,
                "utilization_state": utilization_state,
                "recommended_action": stats["recommended_action"],
            }
            if stats["passed"]:
                o["levels"]["l5_effective_work"] = _make_level(
                    "pass",
                    (
                        f"Effective work verified [{STATUS_ACTIVE_EFFECTIVE}] "
                        f"(invoked={invoked}, effective={effective}, "
                        f"effective_with_benefit={effective_with_benefit})."
                    ),
                    evidence,
                )
            else:
                if utilization_state == STATUS_UNREALIZED_POTENTIAL:
                    fail_detail = (
                        f"EffectiveWorkGate failed [{STATUS_UNREALIZED_POTENTIAL}]: "
                        f"invoked=0, effective={effective}, "
                        f"effective_with_benefit={effective_with_benefit} "
                        "(zero invocation is an unresolved integration/discovery gap, "
                        "never evidence of negative utility — diagnose and wire, never delete)."
                    )
                    remediation_msg = (
                        f"Diagnose trigger, discovery, and consumer wiring for {oid} "
                        "(UNREALIZED_POTENTIAL; never delete on invoked=0) and exercise it "
                        "in live execution so .ops/capability_ledger.jsonl records verified benefit."
                    )
                else:
                    fail_detail = (
                        f"EffectiveWorkGate failed [{STATUS_ACTIVE_LOW_EFFECT}]: "
                        f"invoked={invoked}, effective={effective}, "
                        f"effective_with_benefit={effective_with_benefit} "
                        "(all three must be > 0; investigate, tune, and comparatively evaluate "
                        "before considering retirement)."
                    )
                    remediation_msg = (
                        f"Investigate and tune {oid} (ACTIVE_LOW_EFFECT) so live runs in "
                        ".ops/capability_ledger.jsonl record positive measured benefit, or run "
                        "a fair comparative evaluation."
                    )
                o["levels"]["l5_effective_work"] = _make_level(
                    "fail",
                    fail_detail,
                    evidence,
                )
                if o["verdict"] not in STRICT_FAILING_VERDICTS:
                    o["verdict"] = "INEFFECTIVE_SHELFWARE"
                    o["reason"] = fail_detail
                    o["remediation"] = remediation_msg
                gate_failing_organs.append(oid)
    elif strict_wiring:
        for o in organs:
            if o.get("verdict") == "OPTIONAL_UNMERGED":
                continue
            o["levels"]["l5_effective_work"] = _make_level(
                "skip",
                "Skipped under --strict-wiring (clean CI checkout without live .ops/capability_ledger.jsonl); "
                "use --strict on live repos or Axis-C Consumer Crucible.",
            )

    counts = {v.lower(): 0 for v in VERDICTS}
    counts.setdefault("ineffective_shelfware", 0)
    fail_set = (
        STRICT_LIVE_FAILING_VERDICTS
        if strict_live
        else (STRICT_FAILING_VERDICTS if (strict or strict_wiring) else FAILING_VERDICTS)
    )
    if gate_enabled:
        fail_set = fail_set | EFFECTIVE_WORK_FAILING_VERDICTS

    failing_organs: list[str] = []
    unrealized_required_organs: list[str] = []

    for o in organs:
        verdict = o["verdict"]
        key = verdict.lower()
        if key in counts:
            counts[key] += 1
        is_optional = verdict == "OPTIONAL_UNMERGED"
        is_unrealized = (
            not is_optional
            and bool(o.get("required", True))
            and o.get("invoked", 0) == 0
            and o.get("utilization_state") == STATUS_UNREALIZED_POTENTIAL
        )
        if is_unrealized:
            unrealized_required_organs.append(o["id"])
        # Fail closed on 0-invocation required organs unless caller explicitly opted into --strict-wiring.
        fail_for_unrealized = is_unrealized and not strict_wiring
        if (
            verdict in fail_set
            or (gate_enabled and o["id"] in gate_failing_organs)
            or fail_for_unrealized
        ):
            failing_organs.append(o["id"])

    if gate_enabled:
        gate_passed = effective_work_summary["ledger_exists"] and not gate_failing_organs
    elif strict_wiring:
        gate_passed = True
    else:
        gate_passed = not unrealized_required_organs
    ok = not failing_organs and gate_passed
    exit_code = 0 if ok else 1
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    backlog_path_str: str | None = None
    backlog_count = 0
    ops_dir = root / ".ops"
    should_persist_backlog = persist_backlog is True or (persist_backlog is None and ops_dir.is_dir())
    if should_persist_backlog:
        backlog_entries: list[dict[str, Any]] = []
        for o in organs:
            oid = o["id"]
            if o.get("verdict") == "OPTIONAL_UNMERGED":
                backlog_entries.append(
                    {
                        "organ_id": oid,
                        "kind": "staged_dependency",
                        "classification": STATUS_STAGED_DEPENDENCY,
                        "gap_type": STATUS_STAGED_DEPENDENCY,
                        "recommended_action": "wire_when_merged",
                        "reason": str(o.get("reason") or "Optional staged dependency not yet merged."),
                    }
                )
            elif o.get("utilization_state") == STATUS_UNREALIZED_POTENTIAL:
                stats = gate_per_organ.get(oid, {})
                backlog_entries.append(
                    {
                        "organ_id": oid,
                        "kind": "organ",
                        "classification": STATUS_UNREALIZED_POTENTIAL,
                        "gap_type": STATUS_INTEGRATION_GAP,
                        "recommended_action": str(stats.get("recommended_action") or "diagnose_and_integrate"),
                        "diagnostic_checks": list(stats.get("diagnostic_checks") or []),
                        "reason": str(o.get("reason") or "invoked == 0 (UNREALIZED_POTENTIAL)"),
                    }
                )
        try:
            backlog_res = upsert_integration_backlog(
                ops_dir,
                backlog_entries,
                source="organ_activation_audit",
                resolve_active_ids=[
                    oid
                    for oid in effective_work_summary["active_effective_organs"]
                    if gate_per_organ.get(oid, {}).get("invoked", 0) > 0
                ],
            )
            backlog_path_str = backlog_res["path"]
            backlog_count = int(backlog_res.get("entry_count", 0))
        except Exception:
            pass

    return {
        "schema_version": SCHEMA_VERSION,
        "command": "fractalpus.organ_activation_audit",
        "repo_root": str(root),
        "ok": ok,
        "strict": bool(strict),
        "strict_wiring": bool(strict_wiring),
        "strict_live": bool(strict_live),
        "exit_code": exit_code,
        "elapsed_ms": elapsed_ms,
        "integration_backlog_path": backlog_path_str,
        "integration_backlog_count": backlog_count,
        "wiring_bridges": {
            "ok": bool(wiring_bridge_report.get("ok")),
            "wired_count": int(wiring_bridge_report.get("wired_count", 0)),
            "total_count": int(wiring_bridge_report.get("total_count", 0)),
            "activated_count": int(bridge_activation_report.get("activated_count", 0))
            if isinstance(bridge_activation_report, Mapping)
            else 0,
        },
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
            "ineffective_shelfware": counts["ineffective_shelfware"],
            "dormant": counts["dormant"],
            "unrealized_potential": len(effective_work_summary["unrealized_potential_organs"]),
            "optional_unmerged": counts["optional_unmerged"],
            "failing": len(failing_organs),
        },
        "failing_organs": failing_organs,
        "effective_work_gate": {
            "enabled": gate_enabled,
            "auto_enabled_reason": auto_enabled_reason,
            "passed": gate_passed,
            "failing_organs": gate_failing_organs,
            "utilization_buckets": {
                "unrealized_potential": effective_work_summary["unrealized_potential_organs"],
                "active_low_effect": effective_work_summary["active_low_effect_organs"],
                "active_effective": effective_work_summary["active_effective_organs"],
            },
            "per_organ": gate_per_organ,
        },
        "organs": organs,
    }


def run_effective_dogfood_verification(
    repo_root: Path | str | None = None,
    *,
    organ_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run live isolated dogfood verification for all registered core organs."""
    from .smartscripts.recorder import PROVENANCE_LIVE, emit_capability_ledger_event

    t0 = time.perf_counter()
    pkg_root = _package_root()
    source_root = _resolve_default_repo_root(repo_root)
    shipped_cfg, _active_cfg, _sources = _load_configs(source_root, pkg_root, None, None)

    records = _select_organ_records(organ_ids)

    dogfood_results: dict[str, dict[str, Any]] = {}
    dogfood_failures: list[str] = []
    audit_report: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix="fractalpus_effective_dogfood_") as tmp_dir_str:
        sandbox_root = Path(tmp_dir_str)
        try:
            ops_dir = _setup_dogfood_sandbox(sandbox_root, shipped_cfg)
            ledger_path = ops_dir / "capability_ledger.jsonl"

            for rec in records:
                oid = rec["id"]
                dogfood_fn = rec.get("dogfood_fn")
                is_optional = bool(rec.get("optional_until_merged")) and not bool(rec.get("required", True))
                if not callable(dogfood_fn):
                    if is_optional:
                        dogfood_results[oid] = {"ok": True, "skipped": True, "reason": "optional_unmerged"}
                        continue
                    dogfood_results[oid] = {
                        "ok": False,
                        "error": f"Core organ {oid!r} is missing self-registered dogfood_fn.",
                    }
                    dogfood_failures.append(oid)
                    continue

                emit_capability_ledger_event(
                    ledger_path,
                    capability_id=f"organ:{oid}",
                    state="invoked",
                    kind="organ",
                    detail={"dogfood": True, "organ_id": oid},
                    provenance=PROVENANCE_LIVE,
                )

                organ_t0 = time.perf_counter()
                try:
                    res = dogfood_fn(sandbox_root, pkg_root, shipped_cfg)
                except Exception as exc:  # noqa: BLE001
                    dogfood_results[oid] = {
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    dogfood_failures.append(oid)
                    continue

                if not isinstance(res, Mapping):
                    dogfood_results[oid] = {
                        "ok": False,
                        "error": f"dogfood_fn returned non-mapping: {type(res).__name__}",
                    }
                    dogfood_failures.append(oid)
                    continue

                res_dict = dict(res)
                if not res_dict.get("ok"):
                    dogfood_results[oid] = res_dict
                    dogfood_failures.append(oid)
                    continue

                elapsed_ms = (time.perf_counter() - organ_t0) * 1000.0
                # A successful smoke run alone says nothing about savings.
                # Only explicit measurements may generate an effective receipt.
                benefit = observed_savings({**res_dict, "dogfood": True})
                detail_payload = {
                    "organ_id": oid,
                    "dogfood": True,
                    "elapsed_ms": elapsed_ms,
                    "measured_benefit": benefit,
                    "evidence": res_dict.get("evidence", {}),
                }
                dogfood_results[oid] = {"ok": True, **detail_payload}
                if not benefit:
                    continue

                emit_capability_ledger_event(
                    ledger_path,
                    capability_id=f"organ:{oid}",
                    state="effective",
                    kind="organ",
                    detail=detail_payload,
                    provenance=PROVENANCE_LIVE,
                )

            audit_report = run_organ_activation_audit(
                repo_root=sandbox_root,
                strict=True,
                require_effective_work=True,
                include_downstream_init=False,
                organ_ids=organ_ids,
            )
        finally:
            _safe_rmtree(sandbox_root)

    gate_info = audit_report.get("effective_work_gate", {})
    per_organ = gate_info.get("per_organ", {}) if isinstance(gate_info, Mapping) else {}
    core_organs = [
        o["id"]
        for o in audit_report.get("organs", [])
        if o.get("verdict") != "OPTIONAL_UNMERGED"
    ]
    unverified_organs: list[str] = []
    for oid in core_organs:
        stats = per_organ.get(oid, {})
        if not (
            stats.get("invoked", 0) > 0
            and stats.get("effective", 0) > 0
            and stats.get("effective_with_benefit", 0) > 0
        ):
            unverified_organs.append(oid)

    ok = (
        bool(audit_report.get("ok"))
        and len(dogfood_failures) == 0
        and len(unverified_organs) == 0
    )
    exit_code = 0 if ok else 1
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "schema_version": SCHEMA_VERSION,
        "command": "fractalpus.organ_activation_audit.verify_effective_dogfood",
        "ok": ok,
        "exit_code": exit_code,
        "elapsed_ms": elapsed_ms,
        "core_organs": core_organs,
        "dogfood_failures": dogfood_failures,
        "unverified_organs": unverified_organs,
        "dogfood_results": dogfood_results,
        "audit_report": audit_report,
    }


def run_dogfood_smoke_verification(
    repo_root: Path | str | None = None,
    *,
    organ_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run isolated dogfood smoke execution for all registered core organs without fabricating savings."""
    t0 = time.perf_counter()
    pkg_root = _package_root()
    source_root = _resolve_default_repo_root(repo_root)
    shipped_cfg, _active_cfg, _sources = _load_configs(source_root, pkg_root, None, None)

    records = _select_organ_records(organ_ids)

    core_organs: list[str] = []
    dogfood_results: dict[str, dict[str, Any]] = {}
    dogfood_failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="fractalpus_dogfood_smoke_") as tmp_dir_str:
        sandbox_root = Path(tmp_dir_str)
        try:
            _setup_dogfood_sandbox(sandbox_root, shipped_cfg)

            for rec in records:
                oid = rec["id"]
                dogfood_fn = rec.get("dogfood_fn")
                is_optional = bool(rec.get("optional_until_merged")) and not bool(
                    rec.get("required", True)
                )
                if not callable(dogfood_fn):
                    if is_optional:
                        dogfood_results[oid] = {
                            "ok": True,
                            "skipped": True,
                            "reason": "optional_unmerged",
                        }
                        continue
                    core_organs.append(oid)
                    dogfood_results[oid] = {
                        "ok": False,
                        "error": f"Core organ {oid!r} is missing self-registered dogfood_fn.",
                    }
                    dogfood_failures.append(oid)
                    continue

                core_organs.append(oid)

                organ_t0 = time.perf_counter()
                try:
                    res = dogfood_fn(sandbox_root, pkg_root, shipped_cfg)
                except Exception as exc:  # noqa: BLE001
                    dogfood_results[oid] = {
                        "ok": False,
                        "elapsed_ms": (time.perf_counter() - organ_t0) * 1000.0,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    dogfood_failures.append(oid)
                    continue

                organ_elapsed_ms = (time.perf_counter() - organ_t0) * 1000.0
                if not isinstance(res, Mapping):
                    dogfood_results[oid] = {
                        "ok": False,
                        "elapsed_ms": organ_elapsed_ms,
                        "error": f"dogfood_fn returned non-mapping: {type(res).__name__}",
                    }
                    dogfood_failures.append(oid)
                    continue

                res_dict = dict(res)
                if res_dict.get("ok") is not True:
                    entry: dict[str, Any] = {
                        "ok": False,
                        "elapsed_ms": organ_elapsed_ms,
                        "evidence": res_dict.get("evidence", {}),
                    }
                    if "error" in res_dict:
                        entry["error"] = res_dict["error"]
                    if "detail" in res_dict:
                        entry["detail"] = res_dict["detail"]
                    dogfood_results[oid] = entry
                    dogfood_failures.append(oid)
                    continue

                dogfood_results[oid] = {
                    "ok": True,
                    "elapsed_ms": organ_elapsed_ms,
                    "evidence": res_dict.get("evidence", {}),
                }
        finally:
            _safe_rmtree(sandbox_root)

    min_core_met = (organ_ids is not None) or (len(core_organs) >= 10)
    ok = bool(core_organs) and min_core_met and len(dogfood_failures) == 0
    exit_code = 0 if ok else 1
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "schema_version": SCHEMA_VERSION,
        "command": "fractalpus.organ_activation_audit.verify_dogfood_smoke",
        "ok": ok,
        "exit_code": exit_code,
        "elapsed_ms": elapsed_ms,
        "core_organs": core_organs,
        "dogfood_failures": dogfood_failures,
        "dogfood_results": dogfood_results,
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
            f"unit_only_unwired={s.get('unit_only_unwired', 0)} "
            f"ineffective_shelfware={s.get('ineffective_shelfware', 0)} "
            f"dormant={s.get('dormant', 0)} "
            f"unrealized_potential={s.get('unrealized_potential', 0)} "
            f"optional_unmerged={s.get('optional_unmerged', 0)} failing={s.get('failing', 0)}"
        ),
    ]
    gate = report.get("effective_work_gate")
    if isinstance(gate, Mapping) and gate.get("enabled"):
        gate_status = "PASS" if gate.get("passed") else "FAIL"
        reason = gate.get("auto_enabled_reason") or "enabled"
        gate_failing = gate.get("failing_organs", [])
        gate_line = f"EffectiveWorkGate: {gate_status} (reason={reason})"
        if gate_failing:
            gate_line += f" failing=[{', '.join(gate_failing)}]"
        lines.append(gate_line)
    elif report.get("strict_wiring"):
        lines.append("Mode: strict-wiring (L5 effective work gate skipped)")
    lines.append("")
    for o in report.get("organs", []):
        verdict = o.get("verdict", "")
        lines.append(f"  [{verdict:<21}] {o.get('id')} — {o.get('name')}")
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
            "Require live effective work and fail on STRICT_FAILING_VERDICTS "
            "(including CLI_ONLY_SHELFWARE and UNIT_ONLY_UNWIRED)."
        ),
    )
    parser.add_argument(
        "--strict-wiring",
        dest="strict_wiring",
        action="store_true",
        help=(
            "Enforce all STRICT_FAILING_VERDICTS (L1/L2/L3 + AST subpackage wiring) "
            "while skipping L5 EffectiveWorkGate on clean checkouts without .ops/ ledgers. "
            "Cannot weaken --strict or --require-effective-work."
        ),
    )
    parser.add_argument(
        "--strict-live",
        dest="strict_live",
        action="store_true",
        help="Fail on FAILING_VERDICTS and also DORMANT organs.",
    )
    parser.add_argument(
        "--require-effective-work",
        dest="require_effective_work",
        action="store_true",
        default=None,
        help="Enforce EffectiveWorkGate (require invoked>0, effective>0, and positive benefit).",
    )
    parser.add_argument(
        "--verify-effective-dogfood",
        dest="verify_effective_dogfood",
        action="store_true",
        help="Run isolated live dogfood verification across all registered core organs.",
    )
    parser.add_argument(
        "--verify-dogfood-smoke",
        dest="verify_dogfood_smoke",
        action="store_true",
        help=(
            "Run isolated dogfood smoke execution across all registered core organs "
            "without fabricating savings metrics."
        ),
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
    parser.add_argument(
        "--changed-files",
        dest="changed_files",
        action="extend",
        nargs="+",
        default=None,
        help=(
            "Fast diff-scoped subpackage wiring check: inspect only fractalpus/<subpkg>/ "
            "subpackages touched by the given file path(s)."
        ),
    )
    parser.add_argument(
        "--subpackage",
        dest="subpackages",
        action="extend",
        nargs="+",
        default=None,
        help=(
            "Fast subpackage wiring check: inspect only the named fractalpus/<subpkg>/ "
            "subpackage(s)."
        ),
    )
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    if args.changed_files or args.subpackages:
        from .organ_probes.subpackage_wiring_coverage import audit_changed_files_wiring

        target_root = _resolve_default_repo_root(args.repo)
        result = audit_changed_files_wiring(
            target_root,
            changed_files=args.changed_files or (),
            subpackages=args.subpackages or (),
        )
        if args.as_json:
            print(json.dumps(result, indent=2))
        else:
            status = "OK" if result.get("ok") else "FAIL"
            print(
                f"Diff-Scoped Organ Wiring Audit: {status} "
                f"(verdict={result.get('verdict')}, "
                f"checked={len(result.get('checked_subpackages', []))}, "
                f"unwired={len(result.get('unwired_subpackages', []))}, "
                f"elapsed={result.get('elapsed_ms')}ms)"
            )
            for subpkg in result.get("checked_subpackages", []):
                info = result.get("subpackages", {}).get(subpkg, {})
                print(f"  [{info.get('classification', 'UNKNOWN'):<21}] fractalpus/{subpkg}/")
        return int(result["exit_code"])
    if args.verify_dogfood_smoke and (
        args.strict or args.strict_live or args.strict_wiring
        or args.require_effective_work or args.verify_effective_dogfood
    ):
        parser.error("--verify-dogfood-smoke must run independently")
    if args.verify_dogfood_smoke:
        result = run_dogfood_smoke_verification(
            repo_root=args.repo,
            organ_ids=args.organs,
        )
        if args.as_json:
            print(json.dumps(result, indent=2))
        else:
            status = "OK" if result.get("ok") else "FAIL"
            print(
                f"Dogfood Smoke Verification: {status} "
                f"(exit_code={result.get('exit_code')}, "
                f"organs={len(result.get('core_organs', []))}, "
                f"failures={len(result.get('dogfood_failures', []))}, "
                f"elapsed={result.get('elapsed_ms')}ms)"
            )
            if result.get("dogfood_failures"):
                print(f"  dogfood_failures: {', '.join(result['dogfood_failures'])}")
            for oid in result.get("core_organs", []):
                entry = result.get("dogfood_results", {}).get(oid, {})
                mark = "PASS" if entry.get("ok") is True else "FAIL"
                line = f"  [{mark}] {oid}"
                if entry.get("elapsed_ms") is not None:
                    line += f" ({entry['elapsed_ms']:.2f}ms)"
                if entry.get("error"):
                    line += f" — {entry['error']}"
                print(line)
        return int(result["exit_code"])

    if args.verify_effective_dogfood:
        result = run_effective_dogfood_verification(
            repo_root=args.repo,
            organ_ids=args.organs,
        )
        if args.as_json:
            print(json.dumps(result, indent=2))
        else:
            status = "OK" if result.get("ok") else "FAIL"
            print(
                f"Effective Dogfood Verification: {status} "
                f"(exit_code={result.get('exit_code')}, elapsed={result.get('elapsed_ms')}ms)"
            )
            if result.get("dogfood_failures"):
                print(f"  dogfood_failures: {', '.join(result['dogfood_failures'])}")
            if result.get("unverified_organs"):
                print(f"  unverified_organs: {', '.join(result['unverified_organs'])}")
            if isinstance(result.get("audit_report"), dict):
                print(format_human(result["audit_report"]))
        return int(result["exit_code"])

    report = run_organ_activation_audit(
        repo_root=args.repo,
        strict=args.strict,
        strict_wiring=args.strict_wiring,
        strict_live=args.strict_live,
        require_effective_work=args.require_effective_work,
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
