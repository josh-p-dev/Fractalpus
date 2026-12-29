"""Organ probe cell: Ghost Hands."""

from __future__ import annotations

import json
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


def _has_nonempty_field(obj: dict[str, Any], key: str) -> bool:
    if key not in obj:
        return False
    val = obj[key]
    if val is None:
        return False
    if isinstance(val, str):
        return bool(val.strip())
    if isinstance(val, (dict, list, tuple, set)):
        return bool(val)
    if key == "timestamp" and isinstance(val, (int, float)) and not isinstance(val, bool):
        return True
    if key in ("ok", "ready") and isinstance(val, bool):
        return True
    return not isinstance(val, str)


_GHOST_HANDS_LEDGER_PREFIXES = ("fractalpus.ghost_hands", "ghost_hands.")
_NON_LIVE_PROVENANCES = frozenset({"synthetic_test", "dry_run"})


def _scan_ghost_hands_ledger_evidence(ledger_path: Path) -> tuple[bool, int, str | None]:
    """Scan ``.ops/capability_ledger.jsonl`` for live Ghost Hands activation records."""
    try:
        raw = ledger_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, 0, f"unreadable: {exc}"
    live_count = 0
    for line in raw.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        organ_id = str(obj.get("organ_id") or obj.get("capability_id") or "").strip()
        if not organ_id.startswith(_GHOST_HANDS_LEDGER_PREFIXES):
            continue
        prov = str(obj.get("provenance") or "").strip().lower()
        if prov in _NON_LIVE_PROVENANCES:
            continue
        live_count += 1
    return live_count > 0, live_count, None


def _validate_json_object_or_list(path: Path) -> tuple[bool, str | None, dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return False, f"unreadable: {exc}", {}
    if not raw.strip():
        return False, "empty file", {}
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        return False, f"invalid JSON: {exc.msg}", {}
    if isinstance(obj, dict):
        matched_keys = [k for k in obj if _has_nonempty_field(obj, k)]
        if not matched_keys:
            return False, "missing non-empty structured fields", {}
        return True, None, {"keys": matched_keys}
    if isinstance(obj, list):
        nonempty = [item for item in obj if isinstance(item, dict) and any(_has_nonempty_field(item, k) for k in item)]
        if not nonempty:
            return False, "no non-empty structured objects in JSON array", {}
        return True, None, {"records": len(nonempty)}
    return False, "top-level JSON value is not an object or array", {}


def _validate_jsonl_structured(path: Path) -> tuple[bool, str | None, dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return False, f"unreadable: {exc}", {}
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return False, "empty file", {}
    parsed_count = 0
    structured_count = 0
    for idx, line in enumerate(lines, start=1):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            return False, f"invalid JSON on line {idx}: {exc.msg}", {}
        if not isinstance(obj, dict):
            return False, f"line {idx} is not a JSON object", {}
        parsed_count += 1
        if any(_has_nonempty_field(obj, k) for k in obj):
            structured_count += 1
    if structured_count == 0:
        return False, "no JSON object with any non-empty structured field", {}
    return True, None, {"records": parsed_count, "structured_records": structured_count}


def _validate_cul_ops_receipts(ops: Path) -> tuple[str, str, dict[str, Any]]:
    """Validate structured JSON/JSONL Ghost Hands receipt files under .ops/."""
    outcomes_path = ops / "ghost_hands_outcomes.jsonl"
    if not outcomes_path.exists():
        legacy_outcomes = ops / "cul_outcomes.jsonl"
        if legacy_outcomes.exists():
            outcomes_path = legacy_outcomes
    probe_path = ops / "ghost_hands_probe.json"
    trajectories_path = ops / "ghost_hands_trajectories.jsonl"
    handoffs_path = ops / "ghost_hands_handoffs.json"
    prove_receipt_path = ops / "prove_live_receipt.json"
    ledger_path = ops / "capability_ledger.jsonl"

    present: list[str] = []
    valid: list[str] = []
    invalid: dict[str, str] = {}
    details: dict[str, Any] = {}

    for jsonl_path in (outcomes_path, trajectories_path):
        if jsonl_path.exists():
            present.append(jsonl_path.name)
            ok, err, info = _validate_jsonl_structured(jsonl_path)
            if not ok:
                invalid[jsonl_path.name] = err or "invalid JSONL"
            else:
                valid.append(jsonl_path.name)
                details[jsonl_path.name] = info

    for json_path in (probe_path, handoffs_path, prove_receipt_path):
        if json_path.exists():
            present.append(json_path.name)
            ok, err, info = _validate_json_object_or_list(json_path)
            if not ok:
                invalid[json_path.name] = err or "invalid JSON"
            else:
                valid.append(json_path.name)
                details[json_path.name] = info

    if ledger_path.exists():
        has_live, live_count, ledger_err = _scan_ghost_hands_ledger_evidence(ledger_path)
        if ledger_err is None and has_live:
            present.append(ledger_path.name)
            valid.append(ledger_path.name)
            details[ledger_path.name] = {"live_ghost_hands_events": live_count}

    evidence: dict[str, Any] = {
        "files": present,
        "valid_files": valid,
        "invalid_files": invalid,
        "details": details,
    }
    if not present:
        return (
            "missing",
            (
                "No ghost_hands_outcomes.jsonl, ghost_hands_probe.json, ghost_hands_trajectories.jsonl, "
                "ghost_hands_handoffs.json, prove_live_receipt.json, or live ghost_hands capability_ledger events."
            ),
            evidence,
        )
    if invalid:
        bad = "; ".join(f"{name} ({reason})" for name, reason in invalid.items())
        return "fail", f"Invalid Ghost Hands receipt(s): {bad}.", evidence
    return "pass", f"Validated Ghost Hands receipt(s): {', '.join(valid)}.", evidence


def _run_cul_runtime_smoke() -> tuple[bool, str, dict[str, Any]]:
    """Execute a real zero-flag TierPolicy + kill-switch smoke check in a temp dir."""
    t0 = time.perf_counter()
    try:
        from fractalpus.ghost_hands.tier_policy import ActionTier, TierPolicy
    except Exception as exc:
        return False, f"Failed to import fractalpus.ghost_hands.tier_policy: {exc}", {"error": str(exc)}

    try:
        with tempfile.TemporaryDirectory(prefix="fp_probe_ghost_hands_") as tmp:
            tmp_dir = Path(tmp)
            ks_path = tmp_dir / ".ops" / "ghost_hands_kill_switch"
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
    ks_path = sandbox_root / ".ops" / "dogfood_ghost_hands_ks"
    try:
        from fractalpus.ghost_hands.tier_policy import ActionTier, TierPolicy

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
            "evidence": evidence,
        }
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        return {
            "ok": False,
            "detail": f"TierPolicy dogfood raised {type(exc).__name__}: {exc}",
            "elapsed_ms": elapsed_ms,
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
    name="Ghost Hands",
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

    s_gh = (
        shipped_cfg.get("ghost_hands")
        if isinstance(shipped_cfg.get("ghost_hands"), dict)
        else (shipped_cfg.get("cul") if isinstance(shipped_cfg.get("cul"), dict) else {})
    )
    a_gh = (
        active_cfg.get("ghost_hands")
        if isinstance(active_cfg.get("ghost_hands"), dict)
        else (active_cfg.get("cul") if isinstance(active_cfg.get("cul"), dict) else {})
    )
    s_en = s_gh.get("enabled")
    a_en = a_gh.get("enabled")

    l1_verdict: str | None = None
    if s_en is False or a_en is False:
        l1_verdict = "FLAG_GATED"
        l1 = _make_level(
            "fail",
            f"ghost_hands.enabled must be True by default (shipped={s_en!r}, active={a_en!r}).",
            {"shipped_enabled": s_en, "active_enabled": a_en},
        )
    elif s_en is not True and a_en is not True:
        l1_verdict = "FLAG_GATED"
        l1 = _make_level(
            "fail",
            f"ghost_hands.enabled is missing or non-boolean True (shipped={s_en!r}, active={a_en!r}).",
            {"shipped_enabled": s_en, "active_enabled": a_en},
        )
    else:
        l1 = _make_level(
            "pass",
            "ghost_hands.enabled is True by default in shipped and active config.",
            {"shipped_enabled": s_en, "active_enabled": a_en},
        )

    gh_path = _find_repo_file(repo_root, package_root, "fractalpus/ghost_hands/ghost_hands.py")
    runtime_path = _find_repo_file(repo_root, package_root, "fractalpus/ghost_hands/runtime.py")
    missing = [
        name
        for name, p in (
            ("fractalpus/ghost_hands/ghost_hands.py", gh_path),
            ("fractalpus/ghost_hands/runtime.py", runtime_path),
        )
        if p is None
    ]
    if missing:
        l2_verdict: str | None = "HALF_WIRED"
        l2 = _make_level("fail", f"Missing Ghost Hands runtime file(s): {', '.join(missing)}.", {"missing": missing})
    else:
        smoke_ok, smoke_msg, smoke_ev = _run_cul_runtime_smoke()
        smoke_ev["files"] = [str(gh_path), str(runtime_path)]
        if not smoke_ok:
            l2_verdict = "HALF_WIRED"
            l2 = _make_level("fail", smoke_msg, smoke_ev)
        else:
            l2_verdict = None
            l2 = _make_level("pass", smoke_msg, smoke_ev)

    def _check_l3(res: dict[str, Any]) -> dict[str, Any]:
        gen = res.get("generated_config") or {}
        gen_gh = (
            gen.get("ghost_hands")
            if isinstance(gen.get("ghost_hands"), dict)
            else (gen.get("cul") if isinstance(gen.get("cul"), dict) else {})
        )
        if gen_gh.get("enabled") is False:
            return _make_level("fail", "Downstream init disabled ghost_hands.enabled.", {"ghost_hands_enabled": False})
        return _make_level("pass", "Downstream init preserves ghost_hands.enabled default.", {"ghost_hands_enabled": gen_gh.get("enabled")})

    l3 = _l3_level_from_shared(init_res, _check_l3)

    ops = repo_root / ".ops"
    l4_status, l4_msg, l4_ev = _validate_cul_ops_receipts(ops)
    l4 = _make_level(l4_status, l4_msg, l4_ev)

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
