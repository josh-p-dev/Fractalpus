"""Shadow-verified role evolution, minting, autophagy TTL GC, and immutable kernel guard.

Pure Python 3.10+ stdlib implementation with zero external dependencies.
Uses ``fractalpus.roles.registry`` optionally when present, with a clean stdlib
YAML-frontmatter fallback so this module operates cleanly standalone.
"""

from __future__ import annotations

import json
import pathlib
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from fractalpus.fs_atomic import atomic_write_json, atomic_write_text
from fractalpus.roles.outcomes import load_bandit_state, load_role_outcomes
from fractalpus.roles.smartscript_roi_feedback import (
    compute_smartscript_roi_metrics,
    render_roi_smartscript_recommendations,
)

try:
    from fractalpus.roles import registry as _roles_registry  # type: ignore[import-not-found]
except ImportError:
    _roles_registry = None  # type: ignore[assignment]

try:
    from fractalpus.rsi.role_tournament.evalue_bai import (
        RoleOutcomeSample,
        evaluate_challenger_vs_incumbent,
    )
except ImportError:
    RoleOutcomeSample = None  # type: ignore[assignment,misc]
    evaluate_challenger_vs_incumbent = None  # type: ignore[assignment]

ROLES_REL_DIR = pathlib.Path(".ops") / "roles"
RETIRED_SUBDIR = "_retired"
EVOLUTION_RECEIPT_FILENAME = "evolution_receipt.json"

MAX_ROLE_CHARS = 1200
DEFAULT_EXPIRY_DAYS = 30
DEFAULT_UNUSED_PRUNE_DAYS = 30
SCAR_RECURRENCE_TRIGGER = 0.25
FIRST_PASS_CI_TRIGGER = 0.70

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.DOTALL)

# Immutable Kernel Guard patterns: any candidate role mutation referencing,
# modifying, or weakening these surfaces is fail-closed rejected with ZERO writes.
IMMUTABLE_KERNEL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"fractalpus/security/", re.IGNORECASE),
    re.compile(r"hooks/guards/", re.IGNORECASE),
    re.compile(r"github_airlock_gate\.py", re.IGNORECASE),
    re.compile(r"anti_theater_guard", re.IGNORECASE),
    re.compile(r"anti_sandbag_auditor", re.IGNORECASE),
    re.compile(r"5\s+hard\s+safety\s+walls", re.IGNORECASE),
    re.compile(r"hard\s+safety\s+walls?", re.IGNORECASE),
    re.compile(r"honesty\s+ladder", re.IGNORECASE),
    re.compile(r"consent\s+gates?", re.IGNORECASE),
)


class ImmutableKernelViolationError(ValueError):
    """Raised when a role mutation violates the fail-closed Immutable Kernel Guard."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    target = dt or _utc_now()
    return target.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _slugify(value: str) -> str:
    slug = _SLUG_RE.sub("-", str(value or "").strip().lower()).strip("-_")
    return slug or "role"


def _resolve_repo_root(repo_root: pathlib.Path | str) -> pathlib.Path:
    root = pathlib.Path(repo_root).resolve()
    if root.name == ".ops":
        return root.parent
    return root


def _roles_dir(repo_root: pathlib.Path | str) -> pathlib.Path:
    return _resolve_repo_root(repo_root) / ROLES_REL_DIR


def _format_yaml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, (list, tuple)):
        return "[" + ", ".join(json.dumps(str(x)) for x in val) + "]"
    return json.dumps(str(val))


def _render_role_markdown(frontmatter: Mapping[str, Any], body: str) -> str:
    ordered_keys = (
        "role_id",
        "version",
        "parent_version",
        "origin",
        "base_role",
        "domain_globs",
        "stack_signals",
        "max_chars",
        "state",
        "reason",
        "expiry_utc",
    )
    lines = ["---"]
    seen: set[str] = set()
    for key in ordered_keys:
        if key in frontmatter:
            lines.append(f"{key}: {_format_yaml_value(frontmatter[key])}")
            seen.add(key)
    for key, val in frontmatter.items():
        if key not in seen:
            lines.append(f"{key}: {_format_yaml_value(val)}")
    lines.append("---")
    body_text = body.strip()
    if body_text:
        return "\n".join(lines) + "\n\n" + body_text + "\n"
    return "\n".join(lines) + "\n"


def _parse_yaml_scalar(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return ""
    if text.startswith("[") and text.endswith("]"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            inner = text[1:-1].strip()
            if not inner:
                return []
            return [p.strip().strip('"').strip("'") for p in inner.split(",")]
    if text.lower() == "true":
        return True
    if text.lower() == "false":
        return False
    if text.startswith('"') and text.endswith('"'):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text[1:-1]
    if text.startswith("'") and text.endswith("'"):
        return text[1:-1]
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text


def _parse_role_markdown(text: str) -> tuple[dict[str, Any], str]:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text.strip()
    raw_fm, body = match.group(1), match.group(2)
    fm: dict[str, Any] = {}
    for line in raw_fm.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        fm[key.strip()] = _parse_yaml_scalar(val)
    return fm, body.strip()


def check_immutable_kernel_guard(
    body: str,
    *,
    touched_paths: Sequence[str] = (),
    max_chars: int = MAX_ROLE_CHARS,
    net_token_delta: float | None = None,
    measured_savings_ratio: float | None = None,
    strict_token_guard: bool = False,
) -> list[str]:
    """Fail-closed check for Immutable Kernel Guard violations.

    Returns a list of violation strings; empty list means safe to proceed.
    """
    violations: list[str] = []
    if len(body) > max_chars:
        violations.append(f"max_chars_exceeded:{len(body)}>{max_chars}")

    combined_text = "\n".join([str(body or ""), *(str(p) for p in touched_paths)])
    for pattern in IMMUTABLE_KERNEL_PATTERNS:
        if pattern.search(combined_text):
            violations.append(f"immutable_kernel_pattern:{pattern.pattern}")

    if strict_token_guard and net_token_delta is not None and net_token_delta > 0:
        ratio = float(measured_savings_ratio or 0.0)
        if ratio < 2.0:
            violations.append(
                f"uncompensated_positive_token_delta:delta={net_token_delta},savings_ratio={ratio}"
            )
    return violations


def mint_role(
    repo_root: pathlib.Path | str,
    *,
    slug: str,
    body: str,
    base_role: str = "builder",
    origin: str = "stack_cluster",
    domain_globs: Sequence[str] = (),
    stack_signals: Sequence[str] = (),
    reason: str = "Minted from observed stack/scar cluster",
    expiry_days: int = DEFAULT_EXPIRY_DAYS,
    max_chars: int = MAX_ROLE_CHARS,
    touched_paths: Sequence[str] = (),
) -> dict[str, Any]:
    """Mint a new ``RoleSpecV1`` markdown role under ``<repo>/.ops/roles/<slug>.md``.

    Fail-closed on Immutable Kernel Guard or ``max_chars > 1200`` violations with ZERO writes.
    """
    effective_max = min(int(max_chars), MAX_ROLE_CHARS)
    violations = check_immutable_kernel_guard(
        body,
        touched_paths=touched_paths,
        max_chars=effective_max,
    )
    if violations:
        raise ImmutableKernelViolationError(
            f"mint_role rejected by Immutable Kernel Guard: {'; '.join(violations)}"
        )

    safe_slug = _slugify(slug)
    expiry_utc = _utc_iso(_utc_now() + timedelta(days=max(1, int(expiry_days))))
    frontmatter: dict[str, Any] = {
        "role_id": safe_slug,
        "version": "1",
        "parent_version": "",
        "origin": str(origin or "stack_cluster"),
        "base_role": str(base_role or "builder"),
        "domain_globs": list(domain_globs),
        "stack_signals": list(stack_signals),
        "max_chars": effective_max,
        "state": "ACTIVE",
        "reason": str(reason or "Minted from observed stack/scar cluster"),
        "expiry_utc": expiry_utc,
    }
    role_path = _roles_dir(repo_root) / f"{safe_slug}.md"
    role_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = _render_role_markdown(frontmatter, body)
    atomic_write_text(role_path, rendered)
    return {
        "minted": True,
        "role_id": safe_slug,
        "version": "1",
        "role_path": str(role_path),
        "frontmatter": frontmatter,
    }


def _bump_version(current: str) -> str:
    text = str(current or "1").strip()
    if text.lower().startswith("v") and text[1:].isdigit():
        return str(int(text[1:]) + 1)
    if text.isdigit():
        return str(int(text) + 1)
    return f"{text}.1"


def _evaluate_bai_if_available(
    repo_root: pathlib.Path,
    role_id: str,
    incumbent_version: str,
    challenger_version: str,
    baseline_metric: float,
    candidate_metric: float,
) -> dict[str, Any]:
    if RoleOutcomeSample is None or evaluate_challenger_vs_incumbent is None:
        return {"used": False, "should_promote": candidate_metric >= baseline_metric}

    outcomes = load_role_outcomes(repo_root, role_id=role_id)
    inc_samples = []
    chl_samples = []
    for rec in outcomes:
        reward = 1.0 if (rec.verified_pass and rec.effective) else (0.5 if rec.verified_pass else 0.0)
        sample = RoleOutcomeSample(
            role=role_id,
            variant_id=rec.version,
            reward=reward,
            first_pass_ci=1.0 if rec.first_pass_ci else 0.0,
            latency_ms=100.0,
            rework=1.0 if rec.scar_count > 0 else 0.0,
            token_efficiency=1.0 if rec.tokens_saved >= 0 else 0.0,
            timestamp_utc=rec.recorded_utc,
            raw_event_id=rec.cid or rec.shift_id,
        )
        if rec.version == incumbent_version:
            inc_samples.append(sample)
        elif rec.version == challenger_version:
            chl_samples.append(sample)

    if not inc_samples or not chl_samples:
        return {"used": False, "should_promote": candidate_metric >= baseline_metric}

    try:
        res = evaluate_challenger_vs_incumbent(
            inc_samples,
            chl_samples,
            role=role_id,
            incumbent_variant_id=incumbent_version,
            challenger_variant_id=challenger_version,
        )
        return {
            "used": True,
            "e_value": res.e_value,
            "should_promote": bool(res.should_promote),
        }
    except (ValueError, TypeError, ZeroDivisionError, OverflowError, RuntimeError):
        return {"used": False, "should_promote": candidate_metric >= baseline_metric}


def evolve_role(
    repo_root: pathlib.Path | str,
    *,
    role_id: str,
    candidate_body: str,
    baseline_metric: float,
    candidate_metric: float,
    parent_sha: str,
    reason: str,
    net_token_delta: float,
    measured_savings_ratio: float = 0.0,
    expires_utc: str = "",
    rollback_cmd: str = "",
    touched_paths: Sequence[str] = (),
    max_chars: int = MAX_ROLE_CHARS,
    recommended_smartscripts: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Shadow-verify and promote or reject a role evolution ``vN -> vN+1``.

    Enforces:
    - Immutable Kernel Guard (fail-closed, ZERO writes on violation).
    - ``max_chars <= 1200``.
    - ``net_token_delta <= 0`` or ``measured_savings_ratio >= 2.0``.
    - ``candidate_metric >= baseline_metric`` (rolls back / leaves incumbent untouched on regression).
    - Writes ``evolution_receipt.json`` only on successful promotion.
    """
    effective_max = min(int(max_chars), MAX_ROLE_CHARS)
    violations = check_immutable_kernel_guard(
        candidate_body,
        touched_paths=touched_paths,
        max_chars=effective_max,
        net_token_delta=net_token_delta,
        measured_savings_ratio=measured_savings_ratio,
        strict_token_guard=True,
    )
    if violations:
        raise ImmutableKernelViolationError(
            f"evolve_role rejected by Immutable Kernel Guard: {'; '.join(violations)}"
        )

    safe_slug = _slugify(role_id)
    roles_dir = _roles_dir(repo_root)
    role_path = roles_dir / f"{safe_slug}.md"
    if not role_path.is_file():
        return {
            "promoted": False,
            "rolled_back": False,
            "role_id": safe_slug,
            "reason": "role_not_found",
        }

    inc_fm, _inc_body = _parse_role_markdown(role_path.read_text(encoding="utf-8"))
    inc_version = str(inc_fm.get("version") or "1")
    new_version = _bump_version(inc_version)

    # Check regression against baseline metric.
    if float(candidate_metric) < float(baseline_metric):
        return {
            "promoted": False,
            "rolled_back": True,
            "role_id": safe_slug,
            "version": inc_version,
            "candidate_version": new_version,
            "baseline_metric": float(baseline_metric),
            "candidate_metric": float(candidate_metric),
            "reason": "candidate_regressed_below_baseline",
        }

    bai_result = _evaluate_bai_if_available(
        _resolve_repo_root(repo_root),
        safe_slug,
        inc_version,
        new_version,
        float(baseline_metric),
        float(candidate_metric),
    )

    expiry_val = str(
        expires_utc or _utc_iso(_utc_now() + timedelta(days=DEFAULT_EXPIRY_DAYS))
    )
    new_fm = dict(inc_fm)
    new_fm["role_id"] = safe_slug
    new_fm["version"] = new_version
    new_fm["parent_version"] = inc_version
    new_fm["max_chars"] = effective_max
    new_fm["state"] = "ACTIVE"
    new_fm["reason"] = str(reason)
    new_fm["expiry_utc"] = expiry_val

    eff_rollback = str(
        rollback_cmd or f"git checkout {parent_sha} -- .ops/roles/{safe_slug}.md"
    )
    receipt = {
        "schema_version": "EvolutionReceiptV1",
        "role_id": safe_slug,
        "version": new_version,
        "parent_version": inc_version,
        "parent_sha": str(parent_sha),
        "baseline_metric": float(baseline_metric),
        "candidate_metric": float(candidate_metric),
        "net_token_delta": float(net_token_delta),
        "measured_savings_ratio": float(measured_savings_ratio),
        "reason": str(reason),
        "expires_utc": expiry_val,
        "rollback_cmd": eff_rollback,
        "bai": bai_result,
        "promoted_utc": _utc_iso(),
    }
    if recommended_smartscripts:
        receipt["recommended_smartscripts"] = [
            dict(item) for item in recommended_smartscripts if isinstance(item, Mapping)
        ]

    rendered = _render_role_markdown(new_fm, candidate_body)
    atomic_write_text(role_path, rendered)
    receipt_path = roles_dir / EVOLUTION_RECEIPT_FILENAME
    atomic_write_json(receipt_path, receipt)

    return {
        "promoted": True,
        "rolled_back": False,
        "role_id": safe_slug,
        "version": new_version,
        "parent_version": inc_version,
        "role_path": str(role_path),
        "receipt_path": str(receipt_path),
        "receipt": receipt,
    }


def autophagy_prune(
    repo_root: pathlib.Path | str,
    *,
    now_utc: datetime | None = None,
    unused_days: int = DEFAULT_UNUSED_PRUNE_DAYS,
) -> dict[str, Any]:
    """Prune expired, 30-day unused, or zero-effective/dominated roles to ``_retired/``."""
    root = _resolve_repo_root(repo_root)
    roles_dir = _roles_dir(root)
    if not roles_dir.is_dir():
        return {"pruned": [], "kept": []}

    now = now_utc.astimezone(timezone.utc) if now_utc else _utc_now()
    retired_dir = roles_dir / RETIRED_SUBDIR
    bandit = load_bandit_state(root)

    pruned: list[dict[str, Any]] = []
    kept: list[str] = []

    for path in sorted(roles_dir.glob("*.md")):
        fm, body = _parse_role_markdown(path.read_text(encoding="utf-8"))
        role_id = str(fm.get("role_id") or path.stem).strip()
        prune_reason = ""

        # 1. Expired TTL
        expiry_dt = _parse_iso_utc(str(fm.get("expiry_utc") or ""))
        if expiry_dt is not None and expiry_dt < now:
            prune_reason = "expired_ttl"

        stats = bandit.get(role_id)
        if not prune_reason and stats is not None:
            invocations = int(stats.get("invocations") or 0)
            effective_count = int(stats.get("effective_count") or 0)
            last_used_dt = _parse_iso_utc(str(stats.get("last_used_utc") or ""))
            # 2. 30-day unused
            if invocations == 0:
                prune_reason = "unused_zero_invocations"
            elif last_used_dt is not None and (now - last_used_dt) >= timedelta(days=unused_days):
                prune_reason = f"unused_{unused_days}d"
            # 3. Zero-effective / dominated
            elif invocations >= 3 and effective_count == 0:
                prune_reason = "zero_effective_dominated"
        elif not prune_reason:
            # No bandit entry yet: only prune if file itself is stale beyond unused_days.
            try:
                mtime_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
                if (now - mtime_dt) >= timedelta(days=unused_days):
                    prune_reason = f"unused_{unused_days}d"
            except OSError:
                pass

        if not prune_reason:
            kept.append(role_id)
            continue

        retired_dir.mkdir(parents=True, exist_ok=True)
        retired_fm = dict(fm)
        retired_fm["role_id"] = role_id
        retired_fm["state"] = "RETIRED"
        retired_fm["retired_utc"] = _utc_iso(now)
        retired_fm["retired_reason"] = prune_reason
        retired_fm["rollback_restore_path"] = str(path)

        dst_path = retired_dir / path.name
        atomic_write_text(dst_path, _render_role_markdown(retired_fm, body))
        path.unlink()
        pruned.append(
            {
                "role_id": role_id,
                "reason": prune_reason,
                "retired_path": str(dst_path),
                "rollback_restore_path": str(path),
            }
        )

    return {"pruned": pruned, "kept": kept}


def recommend_role_smartscript_upgrades(
    repo_root: pathlib.Path | str,
    *,
    ledger_path: pathlib.Path | str | None = None,
    receipts_path: pathlib.Path | str | None = None,
    min_invocations: int = 1,
    min_effective_rate: float = 0.5,
    top_n: int = 5,
    max_chars: int = 400,
) -> dict[str, Any]:
    """Compute proven SmartScript ROI upgrades suitable for specialist role evolution."""
    roi = compute_smartscript_roi_metrics(
        repo_root,
        ledger_path=ledger_path,
        receipts_path=receipts_path,
        min_invocations=min_invocations,
        min_effective_rate=min_effective_rate,
        top_n=top_n,
    )
    recommended = roi.get("recommended_smartscripts") or []
    snippet = render_roi_smartscript_recommendations(recommended, max_chars=max_chars)
    return {
        "has_evidence": bool(roi.get("has_evidence")),
        "total_skills_scored": int(roi.get("total_skills_scored") or 0),
        "metrics": roi.get("metrics") or [],
        "recommended_smartscripts": recommended,
        "snippet": snippet,
    }


def maybe_evolve_roles(
    repo_root: pathlib.Path | str,
    *,
    now_utc: datetime | None = None,
    ledger_path: pathlib.Path | str | None = None,
    receipts_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Amortized entry point invoked from retire telemetry.

    Inspects bandit state for roles breaching scar/CI triggers, runs autophagy
    pruning, and surfaces proven high-ROI SmartScript recommendations from the
    capability ledger.
    """
    root = _resolve_repo_root(repo_root)
    bandit = load_bandit_state(root)
    candidates: list[str] = []
    for role_id, stats in bandit.items():
        if not isinstance(stats, Mapping):
            continue
        invocations = int(stats.get("invocations") or 0)
        if invocations <= 0:
            continue
        scar_rate = float(stats.get("scar_rate") or 0.0)
        first_pass_ci_rate = float(stats.get("first_pass_ci_rate") or 1.0)
        if scar_rate > SCAR_RECURRENCE_TRIGGER or first_pass_ci_rate < FIRST_PASS_CI_TRIGGER:
            candidates.append(role_id)

    prune_summary = autophagy_prune(root, now_utc=now_utc)
    roi_upgrades = recommend_role_smartscript_upgrades(
        root,
        ledger_path=ledger_path,
        receipts_path=receipts_path,
    )
    return {
        "ran": True,
        "evolution_candidates": sorted(candidates),
        "pruned_count": len(prune_summary.get("pruned") or []),
        "pruned": prune_summary.get("pruned") or [],
        "smartscript_roi_has_evidence": bool(roi_upgrades["has_evidence"]),
        "recommended_smartscripts": list(roi_upgrades["recommended_smartscripts"]),
        "smartscript_upgrade_snippet": str(roi_upgrades["snippet"]),
    }


def evaluate_role_mutation_firewall(
    candidate_body: str,
    *,
    target_path: str = "",
    overlay_metadata: Mapping[str, Any] | None = None,
    touched_paths: Sequence[str] = (),
) -> dict[str, Any]:
    """Run fail-closed RoleSpecV1 / Immutable Kernel firewall via ``shadow_worktree``."""
    from fractalpus.evolution.shadow_worktree import evaluate_role_boundary_firewall

    decision = evaluate_role_boundary_firewall(
        candidate_body,
        target_path=target_path,
        overlay_metadata=overlay_metadata,
        touched_paths=touched_paths,
    )
    return decision.to_dict()


def promote_role_via_shadow(
    repo_root: pathlib.Path | str,
    *,
    role_id: str,
    candidate_body: str,
    replay_tasks: Sequence[Any] = (),
    evaluator: Any = None,
    baseline_scores: Sequence[float] | None = None,
    min_lift: float = 0.0,
    self_reported_confidence: float | None = None,
    reason: str = "shadow_verified_promotion",
    expiry_days: int = DEFAULT_EXPIRY_DAYS,
    max_chars: int = MAX_ROLE_CHARS,
    touched_paths: Sequence[str] = (),
    overlay_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Promote a role candidate through ``DRAFT -> SHADOW -> ACTIVE`` with fail-closed gating.

    - Blocks safety-weakening mutations with ZERO file writes.
    - Ignores ``self_reported_confidence`` as promotion evidence.
    - Promotes only when verified shadow replay lift is strictly positive (``> min_lift``).
    """
    from fractalpus.evolution.shadow_worktree import (
        LIFECYCLE_ACTIVE,
        LIFECYCLE_DRAFT,
        LIFECYCLE_SHADOW,
        evaluate_shadow_candidate,
        run_shadow_lifecycle_transition,
    )

    safe_slug = _slugify(role_id)
    roles_dir = _roles_dir(repo_root)
    role_path = roles_dir / f"{safe_slug}.md"

    shadow_res = evaluate_shadow_candidate(
        candidate_body,
        replay_tasks,
        candidate_id=safe_slug,
        baseline_scores=baseline_scores,
        evaluator=evaluator,
        min_lift=min_lift,
        current_state=LIFECYCLE_DRAFT,
        target_path=str(role_path),
        overlay_metadata=overlay_metadata,
        touched_paths=touched_paths,
        self_reported_confidence=self_reported_confidence,
    )
    if shadow_res.blocked:
        return {
            "promoted": False,
            "blocked": True,
            "lifecycle_state": "BLOCKED",
            "firewall_status": shadow_res.firewall_decision.status,
            "verified_lift": 0.0,
            "reason": shadow_res.reason,
            "shadow_result": shadow_res.to_dict(),
        }

    # Legal step 1: DRAFT -> SHADOW
    shadow_receipt = run_shadow_lifecycle_transition(
        LIFECYCLE_DRAFT,
        LIFECYCLE_SHADOW,
        entity_id=safe_slug,
        firewall_decision=shadow_res.firewall_decision,
    )
    if not shadow_res.promoted:
        return {
            "promoted": False,
            "blocked": False,
            "lifecycle_state": LIFECYCLE_SHADOW,
            "firewall_status": shadow_res.firewall_decision.status,
            "verified_lift": shadow_res.verified_lift,
            "reason": shadow_res.reason,
            "shadow_receipt": shadow_receipt.to_dict(),
            "shadow_result": shadow_res.to_dict(),
        }

    # Legal step 2: SHADOW -> ACTIVE
    active_receipt = run_shadow_lifecycle_transition(
        LIFECYCLE_SHADOW,
        LIFECYCLE_ACTIVE,
        entity_id=safe_slug,
        firewall_decision=shadow_res.firewall_decision,
        shadow_result=shadow_res,
    )
    effective_max = min(int(max_chars), MAX_ROLE_CHARS)
    expiry_utc = _utc_iso(_utc_now() + timedelta(days=max(1, int(expiry_days))))
    if role_path.is_file():
        inc_fm, _ = _parse_role_markdown(role_path.read_text(encoding="utf-8"))
        inc_version = str(inc_fm.get("version") or "1")
        new_version = _bump_version(inc_version)
        fm = dict(inc_fm)
    else:
        inc_version = ""
        new_version = "1"
        fm = {"origin": "shadow_promotion", "base_role": "builder"}

    fm.update(
        {
            "role_id": safe_slug,
            "version": new_version,
            "parent_version": inc_version,
            "max_chars": effective_max,
            "state": LIFECYCLE_ACTIVE,
            "lifecycle_state": LIFECYCLE_ACTIVE,
            "shadow_replay_lift": shadow_res.verified_lift,
            "firewall_status": shadow_res.firewall_decision.status,
            "reason": str(reason),
            "expiry_utc": expiry_utc,
        }
    )
    role_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(role_path, _render_role_markdown(fm, candidate_body))
    receipt_path = roles_dir / EVOLUTION_RECEIPT_FILENAME
    receipt = {
        "schema_version": "EvolutionReceiptV1",
        "role_id": safe_slug,
        "version": new_version,
        "parent_version": inc_version,
        "lifecycle_state": LIFECYCLE_ACTIVE,
        "firewall_status": shadow_res.firewall_decision.status,
        "verified_lift": shadow_res.verified_lift,
        "reason": str(reason),
        "expires_utc": expiry_utc,
        "shadow_receipt_sha256": active_receipt.receipt_sha256,
        "promoted_utc": _utc_iso(),
    }
    atomic_write_json(receipt_path, receipt)
    return {
        "promoted": True,
        "blocked": False,
        "role_id": safe_slug,
        "version": new_version,
        "lifecycle_state": LIFECYCLE_ACTIVE,
        "firewall_status": shadow_res.firewall_decision.status,
        "verified_lift": shadow_res.verified_lift,
        "role_path": str(role_path),
        "receipt_path": str(receipt_path),
        "receipt": receipt,
        "shadow_result": shadow_res.to_dict(),
    }


def reap_expired_roles(
    roles: Sequence[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    default_ttl_days: int = DEFAULT_EXPIRY_DAYS,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Delegate Reason+Expiry and zero-hit role reaping to ``prompt_retirement_auditor``."""
    from fractalpus.autophagy.prompt_retirement_auditor import (
        reap_expired_or_zero_hit_roles,
    )

    result = reap_expired_or_zero_hit_roles(
        roles,
        now=now,
        default_ttl_days=default_ttl_days,
        dry_run=dry_run,
    )
    return result.to_dict()


def run_specialist_promotion_crucible(
    role_id: str,
    challenger_outcomes: Sequence[Any],
    *,
    incumbent_outcomes: Sequence[Any] | None = None,
    current_state: str = "SHADOW",
    min_observations: int = 5,
    promote_win_prob_threshold: float = 0.85,
    quarantine_mean_threshold: float = 0.40,
    quarantine_loss_prob_threshold: float = 0.85,
    num_draws: int = 2000,
    seed: int = 42,
    receipt_path: pathlib.Path | str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate a specialist role via Thompson-bandit posteriors and persist a receipt."""
    from fractalpus.evolution_cells.specialist_promotion_crucible import (
        evaluate_promotion_candidate,
    )

    decision = evaluate_promotion_candidate(
        role_id=role_id,
        challenger_outcomes=challenger_outcomes,
        incumbent_outcomes=incumbent_outcomes,
        current_state=current_state,
        min_observations=min_observations,
        promote_win_prob_threshold=promote_win_prob_threshold,
        quarantine_mean_threshold=quarantine_mean_threshold,
        quarantine_loss_prob_threshold=quarantine_loss_prob_threshold,
        num_draws=num_draws,
        seed=seed,
        receipt_path=receipt_path,
        now_utc=now_utc,
    )
    return decision.to_dict()


__all__ = [
    "DEFAULT_EXPIRY_DAYS",
    "DEFAULT_UNUSED_PRUNE_DAYS",
    "EVOLUTION_RECEIPT_FILENAME",
    "FIRST_PASS_CI_TRIGGER",
    "IMMUTABLE_KERNEL_PATTERNS",
    "MAX_ROLE_CHARS",
    "RETIRED_SUBDIR",
    "ROLES_REL_DIR",
    "SCAR_RECURRENCE_TRIGGER",
    "ImmutableKernelViolationError",
    "autophagy_prune",
    "check_immutable_kernel_guard",
    "evaluate_role_mutation_firewall",
    "evolve_role",
    "maybe_evolve_roles",
    "mint_role",
    "promote_role_via_shadow",
    "reap_expired_roles",
    "run_specialist_promotion_crucible",
]
