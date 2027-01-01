"""Organ probe: Native Skill Frontmatter & Mobile-UX Linter (skill_lint_s0)."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _find_repo_file,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
)

_COMPLIANT_SMOKE_SKILL = (
    "---\n"
    "name: smoke-skill\n"
    "description: Validate mobile-first skill frontmatter cleanly. (Fractalpus)\n"
    "---\n\n"
    "# Smoke Skill\n\n"
    "Use [Status](slashCommand;status) and ambitionmaxx phrasing.\n"
)


def dogfood_skill_lint_s0(
    sandbox_root: Path,
    package_root: Path,
    active_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Run real zero-mock lint_skills_dir dogfood check in sandbox_root."""
    t0 = time.perf_counter()
    try:
        from fractalpus.skills_mesh.native_lint_bridge import (
            lint_skill_content,
            lint_skills_dir,
        )
    except ImportError as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        return {
            "ok": False,
            "detail": f"Failed to import fractalpus.skills_mesh.native_lint_bridge: {exc}",
            "elapsed_ms": elapsed_ms,
            "evidence": {"error": str(exc)},
        }

    try:
        work_dir = sandbox_root / ".ops" / "dogfood_skill_lint_s0" / "smoke-skill"
        work_dir.mkdir(parents=True, exist_ok=True)
        skill_file = work_dir / "SKILL.md"
        skill_file.write_text(_COMPLIANT_SMOKE_SKILL, encoding="utf-8")

        report = lint_skills_dir(work_dir.parent)
        bad_report = lint_skill_content(
            "---\nname: bad\ndescription: Fractalpus starts with brand\n---\n\nRun /oops.\n",
            path="bad/SKILL.md",
        )
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        ok = bool(report["ok"]) and report["files_checked"] >= 1 and not bool(bad_report["ok"])
        evidence: dict[str, Any] = {
            "dogfood": "native_lint_bridge.lint_skills_dir",
            "backend": report["backend"],
            "used_native": report["used_native"],
            "files_checked": report["files_checked"],
            "compliant_ok": report["ok"],
            "negative_caught": not bad_report["ok"],
            "negative_violations": len(bad_report["violations"]),
            "elapsed_ms": elapsed_ms,
        }
        detail = (
            f"skill_lint_s0 dogfood passed ({report['backend']}, {report['files_checked']} file(s) in {elapsed_ms}ms)."
            if ok
            else "skill_lint_s0 dogfood assertions failed."
        )
        return {
            "ok": ok,
            "detail": detail,
            "elapsed_ms": elapsed_ms,
            "evidence": evidence,
        }
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        return {
            "ok": False,
            "detail": f"skill_lint_s0 dogfood raised {type(exc).__name__}: {exc}",
            "elapsed_ms": elapsed_ms,
            "evidence": {"error": str(exc), "elapsed_ms": elapsed_ms},
        }


def _run_skill_lint_smoke() -> tuple[bool, str, dict[str, Any]]:
    """Execute a real zero-flag lint_skills_dir smoke check in a temp dir."""
    t0 = time.perf_counter()
    try:
        from fractalpus.quality.skill_lint_remediator import remediate_skills_dir
        from fractalpus.skills_mesh.native_lint_bridge import (
            lint_skill_content,
            lint_skills_dir,
        )
    except ImportError as exc:
        return (
            False,
            f"Failed to import fractalpus.skills_mesh.native_lint_bridge: {exc}",
            {"error": str(exc)},
        )

    try:
        with tempfile.TemporaryDirectory(prefix="fp_probe_skill_lint_") as tmp:
            skill_dir = Path(tmp) / "smoke-skill"
            skill_dir.mkdir(parents=True, exist_ok=True)
            (skill_dir / "SKILL.md").write_text(_COMPLIANT_SMOKE_SKILL, encoding="utf-8")
            report = lint_skills_dir(skill_dir.parent)
            remedy = remediate_skills_dir(skill_dir.parent, apply=False)
            neg = lint_skill_content(
                "---\nname: neg\ndescription: Fractalpus brand first\n---\n\nRun /bad.\n",
                path="neg/SKILL.md",
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            ok = (
                bool(report["ok"])
                and report["files_checked"] == 1
                and bool(remedy["ok"])
                and not bool(neg["ok"])
            )
            evidence: dict[str, Any] = {
                "runtime_smoke": "native_lint_bridge.lint_skills_dir",
                "backend": report["backend"],
                "used_native": report["used_native"],
                "files_checked": report["files_checked"],
                "remediator_ok": bool(remedy["ok"]),
                "negative_violations": len(neg["violations"]),
                "elapsed_ms": elapsed_ms,
            }
            if not ok:
                return False, "skill_lint_s0 runtime smoke assertions failed.", evidence
            return (
                True,
                f"skill_lint_s0 zero-flag smoke passed ({report['backend']}, {elapsed_ms}ms).",
                evidence,
            )
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return (
            False,
            f"skill_lint_s0 runtime smoke raised {type(exc).__name__}: {exc}",
            {"error": str(exc), "elapsed_ms": elapsed_ms},
        )


@register_organ_probe(
    id="skill_lint_s0",
    name="Native Skill Frontmatter & Mobile-UX Linter (skill_lint_s0)",
    required=False,
    optional_until_merged=True,
    order=65,
    dogfood_fn=dogfood_skill_lint_s0,
)
def audit_skill_lint_s0(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    bridge_path = _find_repo_file(
        repo_root,
        package_root,
        "fractalpus/skills_mesh/native_lint_bridge.py",
    )
    if bridge_path is None:
        return {
            "id": spec["id"],
            "name": spec["name"],
            "verdict": "OPTIONAL_UNMERGED",
            "required": bool(spec["required"]),
            "optional_until_merged": bool(spec["optional_until_merged"]),
            "levels": {
                "l1_config_default_on": _make_level("skip", "Optional organ not yet merged on branch.", {}),
                "l2_zero_flag_runtime": _make_level("skip", "native_lint_bridge.py not present.", {}),
                "l3_downstream_init": _make_level("skip", "Skipped (optional_until_merged).", {}),
                "l4_ops_receipts": _make_level("skip", "Skipped (optional_until_merged).", {}),
            },
            "reason": "Optional organ skill_lint_s0 not yet merged on this branch.",
            "remediation": "",
        }

    l1 = _make_level("pass", "native_lint_bridge.py present.", {"file": str(bridge_path)})
    smoke_ok, smoke_msg, smoke_ev = _run_skill_lint_smoke()
    smoke_ev["file"] = str(bridge_path)
    if not smoke_ok:
        l2_v: str | None = "HALF_WIRED"
        l2 = _make_level("fail", smoke_msg, smoke_ev)
    else:
        l2_v = None
        l2 = _make_level("pass", smoke_msg, smoke_ev)

    l3 = _l3_level_from_shared(init_res)

    skills_dir = repo_root / "skills"
    if skills_dir.is_dir():
        from fractalpus.skills_mesh.native_lint_bridge import lint_skills_dir

        dir_report = lint_skills_dir(skills_dir)
        l4_ev: dict[str, Any] = {
            "skills_dir": str(skills_dir),
            "files_checked": dir_report["files_checked"],
            "violations": len(dir_report["violations"]),
            "backend": dir_report["backend"],
        }
        if dir_report["ok"]:
            l4 = _make_level(
                "pass",
                f"Linted {dir_report['files_checked']} SKILL.md file(s) with 0 violations.",
                l4_ev,
            )
        else:
            l4 = _make_level(
                "missing",
                f"Linted {dir_report['files_checked']} SKILL.md file(s) with {len(dir_report['violations'])} violation(s).",
                l4_ev,
            )
    else:
        l4 = _make_level("missing", "No skills/ directory found in repo_root.", {"skills_dir": str(skills_dir)})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l2_verdict=l2_v,
        l3_verdict="HALF_WIRED",
    )
