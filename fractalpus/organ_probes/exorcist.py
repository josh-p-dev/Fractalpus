"""Organ probe: Exorcist (/exorcise)."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _find_repo_file,
    _has_nonempty_match,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
)


def _run_exorcist_runtime_smoke() -> tuple[bool, str, dict[str, Any]]:
    """Execute a real zero-flag harvest_repo_evidence smoke check in a temp dir."""
    t0 = time.perf_counter()
    try:
        from fractalpus.exorcist import harvest_repo_evidence
    except Exception as exc:
        return False, f"Failed to import fractalpus.exorcist: {exc}", {"error": str(exc)}

    try:
        with tempfile.TemporaryDirectory(prefix="fp_probe_exorcist_") as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "AGENTS.md").write_text("# Smoke Repo\n- Keep it clean.\n", encoding="utf-8")
            (tmp_dir / "app.py").write_text("def hello() -> str:\n    return 'ok'\n", encoding="utf-8")
            packet = harvest_repo_evidence(tmp_dir, max_files=10)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            doc_count = len(packet.instruction_docs)
            ok = packet.schema_version == "1.0" and doc_count >= 1
            evidence: dict[str, Any] = {
                "runtime_smoke": "exorcist.harvest_repo_evidence",
                "schema_version": packet.schema_version,
                "instruction_docs_count": doc_count,
                "elapsed_ms": elapsed_ms,
            }
            if not ok:
                return False, "exorcist.harvest_repo_evidence runtime smoke assertions failed.", evidence
            return (
                True,
                f"exorcist.harvest_repo_evidence zero-flag runtime smoke passed ({doc_count} doc(s) in {elapsed_ms}ms).",
                evidence,
            )
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return False, f"exorcist runtime smoke raised {type(exc).__name__}: {exc}", {"error": str(exc), "elapsed_ms": elapsed_ms}


def dogfood_exorcist(
    sandbox_root: Path,
    package_root: Path,
    active_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Run real zero-mock harvest_repo_evidence dogfood check in sandbox_root."""
    t0 = time.perf_counter()
    try:
        from fractalpus.exorcist import harvest_repo_evidence
    except Exception as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        return {
            "ok": False,
            "detail": f"Failed to import fractalpus.exorcist: {exc}",
            "elapsed_ms": elapsed_ms,
            "saved_ms": 0.01,
            "tokens_saved": 0,
            "usd_saved": 0.0,
            "evidence": {"error": str(exc)},
        }

    try:
        work_dir = sandbox_root / ".ops" / "dogfood_exorcist"
        work_dir.mkdir(parents=True, exist_ok=True)
        agents_md = work_dir / "AGENTS.md"
        if not agents_md.exists():
            agents_md.write_text("# Dogfood Repo\n- Keep it clean.\n", encoding="utf-8")
        app_py = work_dir / "app.py"
        if not app_py.exists():
            app_py.write_text("def hello() -> str:\n    return 'ok'\n", encoding="utf-8")

        packet = harvest_repo_evidence(work_dir, max_files=10)
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        doc_count = len(packet.instruction_docs)
        ok = packet.schema_version == "1.0" and doc_count >= 1
        saved_ms = max(1.0, round(doc_count * 120.0, 2)) if ok else 0.01
        tokens_saved = doc_count * 450 if ok else 0
        usd_saved = round(tokens_saved * 0.000003, 6)
        evidence: dict[str, Any] = {
            "dogfood": "exorcist.harvest_repo_evidence",
            "schema_version": packet.schema_version,
            "instruction_docs_count": doc_count,
            "work_dir": str(work_dir),
            "elapsed_ms": elapsed_ms,
        }
        detail = (
            f"exorcist.harvest_repo_evidence dogfood passed ({doc_count} doc(s) in {elapsed_ms}ms)."
            if ok
            else "exorcist.harvest_repo_evidence dogfood assertions failed."
        )
        return {
            "ok": ok,
            "detail": detail,
            "elapsed_ms": elapsed_ms,
            "saved_ms": saved_ms,
            "tokens_saved": tokens_saved,
            "usd_saved": usd_saved,
            "evidence": evidence,
        }
    except Exception as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        return {
            "ok": False,
            "detail": f"exorcist dogfood raised {type(exc).__name__}: {exc}",
            "elapsed_ms": elapsed_ms,
            "saved_ms": 0.01,
            "tokens_saved": 0,
            "usd_saved": 0.0,
            "evidence": {"error": str(exc), "elapsed_ms": elapsed_ms},
        }


@register_organ_probe(
    id="exorcist",
    name="Exorcist (/exorcise)",
    required=False,
    optional_until_merged=True,
    order=60,
    dogfood_fn=dogfood_exorcist,
)
def audit_exorcist(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    mod_path = _find_repo_file(repo_root, package_root, "fractalpus/exorcist.py")
    skill_path = _find_repo_file(repo_root, package_root, "skills/exorcise/SKILL.md")

    if mod_path is None and skill_path is None:
        return {
            "id": spec["id"],
            "name": spec["name"],
            "verdict": "OPTIONAL_UNMERGED",
            "required": bool(spec["required"]),
            "optional_until_merged": bool(spec["optional_until_merged"]),
            "levels": {
                "l1_config_default_on": _make_level("skip", "Optional organ not yet merged on branch.", {}),
                "l2_zero_flag_runtime": _make_level("skip", "Neither fractalpus/exorcist.py nor skills/exorcise/SKILL.md exists.", {}),
                "l3_downstream_init": _make_level("skip", "Skipped (optional_until_merged).", {}),
                "l4_ops_receipts": _make_level("skip", "Skipped (optional_until_merged).", {}),
            },
            "reason": "Optional organ exorcist (#1866) not yet merged on this branch.",
            "remediation": "",
        }

    missing = [
        name
        for name, p in (
            ("fractalpus/exorcist.py", mod_path),
            ("skills/exorcise/SKILL.md", skill_path),
        )
        if p is None
    ]
    if missing:
        l1 = _make_level("fail", f"Partial exorcist merge; missing: {', '.join(missing)}.", {"missing": missing})
        l2 = _make_level("fail", f"Missing: {', '.join(missing)}.", {"missing": missing})
        l1_v: str | None = "HALF_WIRED"
        l2_v: str | None = "HALF_WIRED"
    else:
        assert mod_path is not None
        l1 = _make_level("pass", "exorcist.py and skills/exorcise/SKILL.md both present.", {})
        l1_v = None
        smoke_ok, smoke_msg, smoke_ev = _run_exorcist_runtime_smoke()
        smoke_ev["file"] = str(mod_path)
        if not smoke_ok:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", smoke_msg, smoke_ev)
        else:
            l2_v = None
            l2 = _make_level("pass", smoke_msg, smoke_ev)

    l3 = _l3_level_from_shared(init_res)
    exo_hits = _has_nonempty_match(repo_root / ".ops", "*exorcis*")
    if exo_hits:
        l4 = _make_level("pass", f"Found exorcist receipt(s): {', '.join(exo_hits)}.", {"files": exo_hits})
    else:
        l4 = _make_level("missing", "No exorcist receipts found in .ops/.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_v,
        l2_verdict=l2_v,
        l3_verdict="HALF_WIRED",
    )
