"""Organ probe cell: BudgetLedger & Privacy Rails."""

from __future__ import annotations

from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _SAFETY_RAIL_KEYS,
    _find_repo_file,
    _has_nonempty_match,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
    _syntax_check_file,
)


@register_organ_probe(
    id="budget_ledger_privacy",
    name="BudgetLedger & Privacy Rails",
    required=True,
    optional_until_merged=False,
    order=30,
)
def audit_budget_ledger_privacy(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    shipped_cfg = ctx.shipped_cfg
    active_cfg = ctx.active_cfg
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    s_rails = shipped_cfg.get("safety_rails") if isinstance(shipped_cfg.get("safety_rails"), dict) else {}
    a_rails = active_cfg.get("safety_rails") if isinstance(active_cfg.get("safety_rails"), dict) else {}
    bad_rails: list[str] = []
    for key in _SAFETY_RAIL_KEYS:
        if s_rails.get(key) is not True:
            bad_rails.append(f"shipped.safety_rails.{key}={s_rails.get(key)!r}")
        if a_rails.get(key) is not True:
            bad_rails.append(f"active.safety_rails.{key}={a_rails.get(key)!r}")

    gi_path = _find_repo_file(repo_root, package_root, ".gitignore")
    gi_text = ""
    if gi_path is not None:
        try:
            gi_text = gi_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            gi_text = ""
    is_initialized_repo = (
        (repo_root / ".ops").is_dir()
        or (repo_root / ".ops" / "fractalpus.json").is_file()
        or (repo_root / "AGENTS.md").is_file()
    )
    is_fractalpus_source_repo = (
        (repo_root / "pyproject.toml").is_file()
        and (repo_root / "fractalpus" / "__init__.py").is_file()
    )
    is_installed_pkg_root = (
        repo_root == package_root
        and not (repo_root / ".git").exists()
        and not (repo_root / "pyproject.toml").is_file()
    )
    is_uninitialized_external_repo = (
        not is_initialized_repo
        and not is_fractalpus_source_repo
        and not is_installed_pkg_root
    )
    gi_missing: list[str] = []
    if not (gi_path is None and is_installed_pkg_root):
        if ".env" not in gi_text:
            gi_missing.append(".env")
        if "*.local.json" not in gi_text:
            gi_missing.append("*.local.json")
        if ".ops/" not in gi_text and ".ops/captures/" not in gi_text:
            gi_missing.append(".ops/ (or .ops/captures/)")

    l1_verdict: str | None = None
    if bad_rails:
        l1_verdict = "BYPASSED"
        l1 = _make_level(
            "fail",
            "Fail-closed safety_rails booleans disabled: " + ", ".join(bad_rails),
            {"bad_rails": bad_rails, "gitignore_missing": gi_missing},
        )
    elif gi_missing and is_uninitialized_external_repo:
        l1 = _make_level(
            "pass",
            "All fail-closed safety_rails are True; uninitialized external repo defers .gitignore privacy patterns to `fractalpus init` (verified by l3_downstream_init).",
            {
                "safety_rails_checked": list(_SAFETY_RAIL_KEYS),
                "uninitialized_repo": True,
                "gitignore_missing_deferred": gi_missing,
            },
        )
    elif gi_missing:
        l1_verdict = "HALF_WIRED"
        l1 = _make_level(
            "fail",
            ".gitignore missing privacy patterns: " + ", ".join(gi_missing),
            {"bad_rails": [], "gitignore_missing": gi_missing},
        )
    else:
        l1 = _make_level(
            "pass",
            "All fail-closed safety_rails are True and .gitignore covers .env, *.local.json, and .ops/ paths.",
            {"safety_rails_checked": list(_SAFETY_RAIL_KEYS)},
        )

    ledger_path = _find_repo_file(repo_root, package_root, "fractalpus/budget/ledger.py")
    if ledger_path is None:
        l2_verdict: str | None = "HALF_WIRED"
        l2 = _make_level("fail", "Missing fractalpus/budget/ledger.py.", {})
    else:
        ok, err = _syntax_check_file(ledger_path)
        if not ok:
            l2_verdict = "HALF_WIRED"
            l2 = _make_level("fail", f"budget/ledger.py failed syntax check: {err}", {})
        else:
            l2_verdict = None
            l2 = _make_level("pass", "fractalpus/budget/ledger.py exists and compiles cleanly.", {"file": str(ledger_path)})

    def _check_l3(res: dict[str, Any]) -> dict[str, Any]:
        gi = res.get("gitignore_text") or ""
        missing_gi = [pat for pat in (".env", "*.local.json") if pat not in gi]
        if missing_gi:
            return _make_level(
                "fail",
                "Downstream init .gitignore missing patterns: " + ", ".join(missing_gi),
                {"missing": missing_gi},
            )
        return _make_level("pass", "Downstream init .gitignore covers .env and *.local.json.", {})

    l3 = _l3_level_from_shared(init_res, _check_l3)

    ops = repo_root / ".ops"
    ledger_hits = _has_nonempty_match(ops, "budget_ledger*")
    if ledger_hits:
        l4 = _make_level("pass", f"Found budget ledger receipt(s): {', '.join(ledger_hits)}.", {"files": ledger_hits})
    else:
        l4 = _make_level("missing", "No non-empty .ops/budget_ledger* receipt found.", {"files": []})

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
