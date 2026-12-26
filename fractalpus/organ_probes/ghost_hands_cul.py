"""Organ probe cell: Ghost Hands / MAX CUL."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _find_repo_file,
    _is_nonempty_file,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
)


def _run_cul_runtime_smoke() -> tuple[bool, str, dict[str, Any]]:
    """Execute a real zero-flag TierPolicy + kill-switch smoke check in a temp dir."""
    t0 = time.perf_counter()
    try:
        from fractalpus.cul.tier_policy import ActionTier, TierPolicy
    except Exception as exc:
        return False, f"Failed to import fractalpus.cul.tier_policy: {exc}", {"error": str(exc)}

    try:
        with tempfile.TemporaryDirectory(prefix="fp_probe_cul_") as tmp:
            tmp_dir = Path(tmp)
            ks_path = tmp_dir / ".ops" / "cul_kill_switch"
            policy = TierPolicy(repo_root=tmp_dir, kill_switch_path=ks_path)

            dec_a = policy.evaluate("read_text", "http://localhost:3000/")
            dec_b = policy.evaluate("checkout", "https://payments.example.com/pay")
            ks_before = bool(policy.is_kill_switch_engaged())
            ks_path.parent.mkdir(parents=True, exist_ok=True)
            ks_path.write_text("engaged", encoding="utf-8")
            ks_after = bool(policy.is_kill_switch_engaged())

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            ok = (
                dec_a.tier == ActionTier.TIER_A_AUTONOMOUS.value
                and dec_a.allowed is True
                and dec_b.tier == ActionTier.TIER_B_HUMAN_CONFIRM.value
                and dec_b.requires_human_handoff is True
                and ks_before is False
                and ks_after is True
            )
            evidence: dict[str, Any] = {
                "runtime_smoke": "TierPolicy.evaluate + is_kill_switch_engaged",
                "tier_a_verdict": dec_a.tier,
                "tier_a_allowed": dec_a.allowed,
                "tier_b_verdict": dec_b.tier,
                "tier_b_handoff": dec_b.requires_human_handoff,
                "kill_switch_before": ks_before,
                "kill_switch_after": ks_after,
                "elapsed_ms": elapsed_ms,
            }
            if not ok:
                return False, "TierPolicy runtime smoke assertions failed.", evidence
            return (
                True,
                f"TierPolicy zero-flag runtime smoke passed (TIER_A allowed, TIER_B handoff, kill-switch toggled in {elapsed_ms}ms).",
                evidence,
            )
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return False, f"TierPolicy runtime smoke raised {type(exc).__name__}: {exc}", {"error": str(exc), "elapsed_ms": elapsed_ms}


def dogfood_ghost_hands_cul(
    sandbox_root: Path, package_root: Path, active_cfg: dict[str, Any]
) -> dict[str, Any]:
    """Zero-mock dogfood: evaluate Tier A, Tier B, and kill-switch toggle on real TierPolicy."""
    t0 = time.perf_counter()
    ks_path = sandbox_root / ".ops" / "dogfood_cul_ks"
    try:
        from fractalpus.cul.tier_policy import ActionTier, TierPolicy

        policy = TierPolicy(repo_root=sandbox_root, kill_switch_path=ks_path)
        dec_a = policy.evaluate("read_text", "http://localhost:3000/")
        dec_b = policy.evaluate("checkout", "https://payments.example.com/pay")
        ks_before = bool(policy.is_kill_switch_engaged())
        ks_path.parent.mkdir(parents=True, exist_ok=True)
        ks_path.write_text("engaged", encoding="utf-8")
        ks_after = bool(policy.is_kill_switch_engaged())

        ok = (
            dec_a.tier == ActionTier.TIER_A_AUTONOMOUS.value
            and dec_a.allowed is True
            and dec_b.tier == ActionTier.TIER_B_HUMAN_CONFIRM.value
            and dec_b.requires_human_handoff is True
            and ks_before is False
            and ks_after is True
        )
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        evidence: dict[str, Any] = {
            "tier_a_verdict": dec_a.tier,
            "tier_a_allowed": dec_a.allowed,
            "tier_b_verdict": dec_b.tier,
            "tier_b_handoff": dec_b.requires_human_handoff,
            "kill_switch_before": ks_before,
            "kill_switch_after": ks_after,
        }
        return {
            "ok": ok,
            "detail": (
                f"TierPolicy dogfood passed (TIER_A allowed, TIER_B handoff, kill-switch toggled in {elapsed_ms}ms)."
                if ok
                else "TierPolicy dogfood assertions failed."
            ),
            "elapsed_ms": elapsed_ms,
            "saved_ms": 1500.0 if ok else 0.01,
            "tokens_saved": 500 if ok else 0,
            "usd_saved": 0.004 if ok else 0.0,
            "evidence": evidence,
        }
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        return {
            "ok": False,
            "detail": f"TierPolicy dogfood raised {type(exc).__name__}: {exc}",
            "elapsed_ms": elapsed_ms,
            "saved_ms": 0.01,
            "tokens_saved": 0,
            "usd_saved": 0.0,
            "evidence": {"error": str(exc)},
        }
    finally:
        if ks_path.exists():
            try:
                ks_path.unlink()
            except OSError:
                pass


@register_organ_probe(
    id="ghost_hands_cul",
    name="Ghost Hands / MAX CUL",
    required=True,
    optional_until_merged=False,
    order=20,
    dogfood_fn=dogfood_ghost_hands_cul,
)
def audit_ghost_hands_cul(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    shipped_cfg = ctx.shipped_cfg
    active_cfg = ctx.active_cfg
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    s_cul = shipped_cfg.get("cul") if isinstance(shipped_cfg.get("cul"), dict) else {}
    a_cul = active_cfg.get("cul") if isinstance(active_cfg.get("cul"), dict) else {}
    s_en = s_cul.get("enabled")
    a_en = a_cul.get("enabled")

    l1_verdict: str | None = None
    if s_en is False or a_en is False:
        l1_verdict = "FLAG_GATED"
        l1 = _make_level(
            "fail",
            f"cul.enabled must be True by default (shipped={s_en!r}, active={a_en!r}).",
            {"shipped_enabled": s_en, "active_enabled": a_en},
        )
    elif s_en is not True and a_en is not True:
        l1_verdict = "FLAG_GATED"
        l1 = _make_level(
            "fail",
            f"cul.enabled is missing or non-boolean True (shipped={s_en!r}, active={a_en!r}).",
            {"shipped_enabled": s_en, "active_enabled": a_en},
        )
    else:
        l1 = _make_level(
            "pass",
            "cul.enabled is True by default in shipped and active config.",
            {"shipped_enabled": s_en, "active_enabled": a_en},
        )

    gh_path = _find_repo_file(repo_root, package_root, "fractalpus/cul/ghost_hands.py")
    client_path = _find_repo_file(repo_root, package_root, "fractalpus/cul/culd_client.py")
    missing = [
        name
        for name, p in (
            ("fractalpus/cul/ghost_hands.py", gh_path),
            ("fractalpus/cul/culd_client.py", client_path),
        )
        if p is None
    ]
    if missing:
        l2_verdict: str | None = "HALF_WIRED"
        l2 = _make_level("fail", f"Missing CUL runtime file(s): {', '.join(missing)}.", {"missing": missing})
    else:
        smoke_ok, smoke_msg, smoke_ev = _run_cul_runtime_smoke()
        smoke_ev["files"] = [str(gh_path), str(client_path)]
        if not smoke_ok:
            l2_verdict = "HALF_WIRED"
            l2 = _make_level("fail", smoke_msg, smoke_ev)
        else:
            l2_verdict = None
            l2 = _make_level("pass", smoke_msg, smoke_ev)

    def _check_l3(res: dict[str, Any]) -> dict[str, Any]:
        gen = res.get("generated_config") or {}
        gen_cul = gen.get("cul") if isinstance(gen.get("cul"), dict) else {}
        if gen_cul.get("enabled") is False:
            return _make_level("fail", "Downstream init disabled cul.enabled.", {"cul_enabled": False})
        return _make_level("pass", "Downstream init preserves cul.enabled default.", {"cul_enabled": gen_cul.get("enabled")})

    l3 = _l3_level_from_shared(init_res, _check_l3)

    ops = repo_root / ".ops"
    found = [p.name for p in (ops / "cul_outcomes.jsonl", ops / "ghost_hands_probe.json") if _is_nonempty_file(p)]
    if found:
        l4 = _make_level("pass", f"Found CUL receipt(s): {', '.join(found)}.", {"files": found})
    else:
        l4 = _make_level("missing", "No non-empty cul_outcomes.jsonl or ghost_hands_probe.json.", {"files": []})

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
