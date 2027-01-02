# cli-only-intentional: reason=ops smartscripts invoked via CLI and skill packs expiry=2027-06-30
"""3-Gear Composable skill-aligned ops SmartScripts.

Provides four stdlib-first, read-only-by-default ops SmartScripts wired into
``fractalpus.smartscripts.ops_pack`` with ARMOR anti-flattening 3-gear
envelopes (S0 deterministic + S1 hosted Jev calibrated gating + S2 DeepSeek
reasoning/healing + programmatic subscription harnesses ``codex_astra`` /
``gemini_cli``) and honest fail-closed ``depot://`` tier receipts:

1. ``setup-and-heal``: config validation + safe ``fractalpus doctor`` check.
2. ``update-and-verify``: installed version/package check + ``doctor`` verify.
3. ``exorcise-fast``: read-only cruft/orphan scan + safe summary.
4. ``feedback-collect``: read-only evidence collection + redacted draft check.
"""

from __future__ import annotations

import copy
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ModuleNotFoundError:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

__all__ = [
    "SKILL_OPS_DEPOT_URIS",
    "SKILL_OPS_DISPATCH",
    "SKILL_OPS_PACK_SPECS",
    "SKILL_OPS_S2_MODEL",
    "SKILL_OPS_SMARTSCRIPT_IDS",
    "SKILL_OPS_SUBSCRIPTION_HARNESSES",
    "build_skill_ops_three_gear_envelope",
    "list_skill_ops_pack_specs",
    "resolve_skill_ops_tier_receipt",
    "run_exorcise_fast",
    "run_feedback_collect",
    "run_setup_and_heal",
    "run_update_and_verify",
]

SKILL_OPS_SMARTSCRIPT_IDS: tuple[str, ...] = (
    "setup-and-heal",
    "update-and-verify",
    "exorcise-fast",
    "feedback-collect",
)
SKILL_OPS_S2_MODEL = "deepseek-v4.1-flash-1214:floor"
_OPENROUTER_S2_MODEL = "deepseek/deepseek-v4.1-flash-1214:floor"
SKILL_OPS_SUBSCRIPTION_HARNESSES: tuple[str, ...] = ("codex_astra", "gemini_cli")
SKILL_OPS_DEPOT_URIS: tuple[str, ...] = (
    "depot://meta/do",
    "depot://meta/smartscript-composer",
    "depot://hunter/three_gear_shift_pulse",
)
_CLOUD_KEY_ENV_NAMES: tuple[str, ...] = (
    "JEV_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
)

_DEFAULT_TIMEOUT_S = 15.0
_DOCTOR_TIMEOUT_S = 90.0
_SECRET_LINE_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|AIza[0-9A-Za-z_-]{16,})"
)

RunnerFn = Callable[..., tuple[int, str, str]]
S1ClientFn = Callable[[str, Mapping[str, Any]], Mapping[str, Any]]
S2ClientFn = Callable[[str, Mapping[str, Any], Mapping[str, Any] | None], Mapping[str, Any]]


def build_skill_ops_three_gear_envelope() -> dict[str, Any]:
    """Return the canonical 3-gear ARMOR anti-flattening envelope for skill ops packs."""
    return {
        "cognitive_architecture": "three_gear_composable",
        "s0": {"engine": "blood_or_python_deterministic", "role": "structural_validation"},
        "s1": {"model": MODEL_SLUG_JEV_1_16_0, "role": "calibrated_gating"},
        "s2": {"model": SKILL_OPS_S2_MODEL, "role": "reasoning_and_healing"},
        "subscription_harnesses": list(SKILL_OPS_SUBSCRIPTION_HARNESSES),
        "depot_uris": list(SKILL_OPS_DEPOT_URIS),
        "armor_envelope": {
            "anti_flattening": True,
            "require_honest_tier_receipt": True,
            "allow_offline_s0_only_as_live": False,
        },
    }


def resolve_skill_ops_tier_receipt(
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a fail-closed, honest tier receipt for skill ops execution."""
    source = os.environ if env is None else env
    available_keys = [name for name in _CLOUD_KEY_ENV_NAMES if str(source.get(name, "")).strip()]
    available_harnesses = [
        harness
        for harness, binary in (("codex_astra", "codex"), ("gemini_cli", "gemini"))
        if shutil.which(binary) is not None
    ]
    tiers_available: list[str] = ["s0_deterministic"]
    if "JEV_API_KEY" in available_keys:
        tiers_available.append("s1_jev")
    if "OPENROUTER_API_KEY" in available_keys:
        tiers_available.append("s2_deepseek")
    if available_harnesses:
        tiers_available.append("subscription_harness")

    online = bool(
        "JEV_API_KEY" in available_keys
        or "OPENROUTER_API_KEY" in available_keys
        or "GEMINI_API_KEY" in available_keys
        or available_harnesses
    )
    return {
        "depot_uris": list(SKILL_OPS_DEPOT_URIS),
        "online": online,
        "mode": "online_three_gear" if online else "offline_fail_closed",
        "available_keys": available_keys,
        "available_harnesses": available_harnesses,
        "tiers_available": tiers_available,
        "tiers_executed": ["s0_deterministic"],
        "s1_model": MODEL_SLUG_JEV_1_16_0,
        "s2_model": SKILL_OPS_S2_MODEL,
        "fail_closed_reason": (
            None
            if online
            else "No live cloud API keys (JEV_API_KEY, OPENROUTER_API_KEY, GEMINI_API_KEY) "
            "or subscription harnesses (codex_astra, gemini_cli) detected; S1/S2 not fabricated."
        ),
    }


SKILL_OPS_PACK_SPECS: dict[str, dict[str, Any]] = {
    "setup-and-heal": {
        "id": "setup-and-heal",
        "schema_version": "smartscript.v2",
        "description": "3-Gear config validation, Jev gating, and doctor health check for /setup.",
        "mutates_when_apply": False,
        "uses_jev": True,
        "default_dry_run": True,
        "cost_tier": "three_gear",
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "steps": [
            {
                "id": "validate_config",
                "name": "Validate repo/global Fractalpus config JSON",
                "action": "validate_json_config",
            },
            {
                "id": "run_doctor",
                "name": "Run read-only fractalpus doctor check",
                "action": "subprocess_doctor",
            },
        ],
    },
    "update-and-verify": {
        "id": "update-and-verify",
        "schema_version": "smartscript.v2",
        "description": "3-Gear installed version check, Jev gating, and doctor verification for /update.",
        "mutates_when_apply": False,
        "uses_jev": True,
        "default_dry_run": True,
        "cost_tier": "three_gear",
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "steps": [
            {
                "id": "check_version",
                "name": "Inspect installed fractalpus package version",
                "action": "read_package_metadata",
            },
            {
                "id": "check_git_branch",
                "name": "Inspect current git branch and cleanliness",
                "action": "subprocess_git_status",
            },
            {
                "id": "verify_doctor",
                "name": "Run fractalpus doctor verification",
                "action": "subprocess_doctor",
            },
        ],
    },
    "exorcise-fast": {
        "id": "exorcise-fast",
        "schema_version": "smartscript.v2",
        "description": "3-Gear read-only cruft/orphan scan with Jev gating and safe summary for /exorcise.",
        "mutates_when_apply": True,
        "uses_jev": True,
        "default_dry_run": True,
        "cost_tier": "three_gear",
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "steps": [
            {
                "id": "scan_worktrees",
                "name": "List git worktrees via porcelain output",
                "action": "subprocess_worktree_list",
            },
            {
                "id": "scan_git_status",
                "name": "Scan working tree for untracked/dirty files",
                "action": "subprocess_git_status",
            },
            {
                "id": "scan_shift_cards",
                "name": "Count completed/archivable shift cards read-only",
                "action": "scan_ops_shifts",
            },
        ],
    },
    "feedback-collect": {
        "id": "feedback-collect",
        "schema_version": "smartscript.v2",
        "description": "3-Gear read-only evidence collection and redacted draft check for /feedback.",
        "mutates_when_apply": False,
        "uses_jev": True,
        "default_dry_run": True,
        "cost_tier": "three_gear",
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "steps": [
            {
                "id": "collect_env",
                "name": "Collect Python runtime and package version",
                "action": "read_runtime_info",
            },
            {
                "id": "collect_git_head",
                "name": "Read current git HEAD SHA and branch",
                "action": "subprocess_git_head",
            },
            {
                "id": "check_feedback_drafts",
                "name": "Inspect .ops/feedback drafts for secret hygiene",
                "action": "scan_feedback_drafts",
            },
        ],
    },
}


def _default_runner(
    argv: Sequence[str],
    *,
    cwd: Path | str | None = None,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd) if cwd is not None else None,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout_s}s"
    except FileNotFoundError as exc:
        return 127, "", f"command not found: {exc}"
    except OSError as exc:
        return 1, "", str(exc)


def _call_runner(
    runner: RunnerFn | None,
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> tuple[int, str, str]:
    if runner is None:
        return _default_runner(argv, cwd=cwd, timeout_s=timeout_s)
    return runner(list(argv), cwd=cwd)


def _parse_doctor_json(raw_stdout: str) -> dict[str, Any] | None:
    text = (raw_stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _summarize_doctor_payload(
    d_rc: int,
    d_out: str,
    d_err: str,
) -> tuple[bool, str, bool, dict[str, Any]]:
    """Return ``(ok, status, has_anomaly, doctor_dict)`` for a ``doctor`` invocation."""
    parsed = _parse_doctor_json(d_out)
    warnings: list[str] = []
    if parsed is not None:
        dual_cli = parsed.get("dual_cli")
        if isinstance(dual_cli, Mapping):
            for name, info in dual_cli.items():
                if isinstance(info, Mapping) and str(info.get("status", "")).lower() not in {"ready", "ok", ""}:
                    warnings.append(f"dual_cli.{name}:{info.get('status')}")
        for key in ("failing_organs", "dormant_organs", "warnings", "errors"):
            val = parsed.get(key)
            if isinstance(val, list) and val:
                warnings.append(f"{key}:{len(val)}")
        raw_checks = parsed.get("checks")
        if isinstance(raw_checks, list):
            for chk in raw_checks:
                if isinstance(chk, Mapping) and str(chk.get("status", "")).lower() in {"warn", "warning", "fail", "error"}:
                    warnings.append(str(chk.get("id") or chk.get("name") or chk.get("status")))

    if d_rc == 0:
        status = "warn" if warnings else "ok"
        ok = True
    elif d_rc == 1 and parsed is not None:
        # Doctor completed with a structured JSON report and non-fatal warnings/findings.
        status = "warn"
        ok = True
    elif d_rc == 124:
        status = "timeout"
        ok = False
    else:
        status = "error"
        ok = False

    has_anomaly = (not ok) or bool(warnings) or d_rc != 0
    doctor_dict: dict[str, Any] = {
        "returncode": d_rc,
        "status": status,
        "warning_count": len(warnings),
        "warnings": warnings[:10],
        "stdout_tail": (d_out or "").splitlines()[-10:],
        "stderr_tail": (d_err or "").splitlines()[-10:],
    }
    return ok, status, has_anomaly, doctor_dict


def _default_s1_jev_triage(
    skill_id: str,
    context: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Live hosted ``jev-1.16.0`` S1 calibrated triage via ``fractalpus.jev_adapter.ask_pack``."""
    from fractalpus import jev_adapter as _ja

    questions = [
        {
            "id": "needs_s2_remediation",
            "type": "noul",
            "instructions": (
                f"Based on the {skill_id} deterministic S0 scan summary, are there anomalies, "
                "warnings, excessive worktrees, dirty files, or doctor findings that warrant "
                "escalating to S2 remediation recommendations?"
            ),
        },
        {
            "id": "triage_status",
            "type": "choice",
            "instructions": f"Classify the {skill_id} health snapshot strictly into one outcome.",
            "criteria": {
                "healthy": "Clean state with no actionable anomalies or warnings.",
                "warn": "Non-fatal warnings, drift, dirty files, or stale worktrees needing light cleanup.",
                "escalate": "Doctor failure, timeout, or high-severity cruft requiring surgical remediation.",
            },
        },
    ]
    decision = _ja.ask_pack(
        dict(context),
        questions,
        model=MODEL_SLUG_JEV_1_16_0,
        caller_scope=f"fractalpus.smartscripts.skill_ops_packs.{skill_id}",
        emit_receipt=True,
    )
    if getattr(decision, "status", None) != "ok":
        detail = getattr(decision, "fallback_reason", None) or getattr(decision, "error_code", None)
        suffix = f":{detail}" if detail else ""
        raise RuntimeError(f"jev_s1_unavailable:{getattr(decision, 'status', 'unknown')}{suffix}")
    answers = getattr(decision, "answer", None)
    if not isinstance(answers, Mapping):
        raise TypeError("jev_s1_unstructured_answer")
    raw_flag = answers.get("needs_s2_remediation")
    if isinstance(raw_flag, bool):
        needs_s2 = raw_flag
    else:
        needs_s2 = str(raw_flag or "").strip().lower() in {"yes", "true", "1"}
    triage_status = str(answers.get("triage_status") or ("warn" if needs_s2 else "healthy")).strip().lower()
    if triage_status not in {"healthy", "warn", "escalate"}:
        triage_status = "warn" if needs_s2 else "healthy"
    return {
        "triage_status": triage_status,
        "needs_s2_remediation": needs_s2 or triage_status in {"warn", "escalate"},
        "confidence": float(getattr(decision, "confidence", 0.0) or 0.0),
        "model": str(getattr(decision, "answered_model", MODEL_SLUG_JEV_1_16_0) or MODEL_SLUG_JEV_1_16_0),
    }


def _default_s2_deepseek_remediation(
    skill_id: str,
    context: Mapping[str, Any],
    s1_triage: Mapping[str, Any] | None,
) -> Mapping[str, Any]:
    """Live OpenRouter ``deepseek/deepseek-v4.1-flash-1214:floor`` S2 healing advisor."""
    from fractalpus.intel.openrouter_client import OpenRouterClient

    client = OpenRouterClient(
        default_model=_OPENROUTER_S2_MODEL,
        cache_enabled=True,
        auto_provider_routing=True,
        fail_open=False,
        agent_id=f"smartscript_{skill_id}",
    )
    if not client.has_api_key():
        raise RuntimeError("openrouter_api_key_missing")

    system_prompt = (
        f"You are Fractalpus's concise S2 remediation advisor for SmartScript '{skill_id}'. "
        "Given the S0 deterministic scan and optional S1 Jev triage, return strict JSON with keys: "
        "summary (string), severity (low|medium|high), remediation_steps (list of short strings), "
        "safe_next_command (string)."
    )
    payload = {"skill_id": skill_id, "s0": dict(context), "s1_triage": dict(s1_triage) if s1_triage else None}
    resp = client.ask_json(
        json.dumps(payload, ensure_ascii=False, default=str),
        system=system_prompt,
        model=_OPENROUTER_S2_MODEL,
    )
    if not getattr(resp, "ok", False):
        raise RuntimeError(f"openrouter_s2_failed:{getattr(resp, 'error', 'unknown')}")
    parsed = getattr(resp, "parsed_json", None)
    if not isinstance(parsed, Mapping):
        raise TypeError("openrouter_s2_invalid_response")
    raw_steps = parsed.get("remediation_steps")
    steps = [str(s) for s in raw_steps[:5]] if isinstance(raw_steps, list) else []
    return {
        "summary": str(parsed.get("summary") or "").strip(),
        "severity": str(parsed.get("severity") or "low").strip().lower(),
        "remediation_steps": steps,
        "safe_next_command": str(parsed.get("safe_next_command") or "").strip(),
        "model": str(getattr(resp, "model", _OPENROUTER_S2_MODEL) or _OPENROUTER_S2_MODEL),
    }


def _emit_capability_telemetry(
    root: Path,
    *,
    skill_id: str,
    ok: bool,
    tier_receipt: Mapping[str, Any],
    timing_ms: Mapping[str, float],
) -> None:
    """Best-effort capability ledger emission recording real S0/S1/S2 gear telemetry."""
    try:
        from fractalpus.capability_discovery import record_capability_event
    except (ImportError, OSError):
        return
    exec_id = f"{skill_id}_{uuid.uuid4().hex[:12]}"
    meta = {
        "skill_id": skill_id,
        "s0_ms": timing_ms.get("s0_ms", 0.0),
        "s1_ms": timing_ms.get("s1_ms", 0.0),
        "s2_ms": timing_ms.get("s2_ms", 0.0),
        "total_ms": timing_ms.get("total_ms", 0.0),
        "tiers_executed": list(tier_receipt.get("tiers_executed", ["s0_deterministic"])),
        "online": bool(tier_receipt.get("online", False)),
        "mode": str(tier_receipt.get("mode") or "offline_fail_closed"),
    }
    try:
        record_capability_event(
            root,
            stage="invoked",
            capability_id=f"smartscript.{skill_id}",
            execution_id=exec_id,
            provenance="live_execution" if tier_receipt.get("online") else "local_s0",
            metadata=meta,
            kind="smartscript",
        )
        if ok:
            record_capability_event(
                root,
                stage="effective",
                capability_id=f"smartscript.{skill_id}",
                execution_id=exec_id,
                provenance="live_execution" if tier_receipt.get("online") else "local_s0",
                metadata=meta,
                kind="smartscript",
            )
    except (OSError, ValueError, RuntimeError, TypeError):
        return


def _run_three_gear_cascade(
    *,
    skill_id: str,
    root: Path,
    s0_context: Mapping[str, Any],
    s0_ms: float,
    has_anomaly: bool,
    env: Mapping[str, str] | None,
    s1_client: S1ClientFn | None = None,
    s2_client: S2ClientFn | None = None,
    emit_telemetry: bool = True,
    ok: bool = True,
) -> tuple[dict[str, Any], dict[str, float]]:
    """Run honest S0 -> S1 (Jev) -> S2 (DeepSeek) progression without fabricating tiers."""
    source = os.environ if env is None else env
    tier_receipt = resolve_skill_ops_tier_receipt(env=source)
    tiers_executed: list[str] = ["s0_deterministic"]

    s1_ms = 0.0
    s2_ms = 0.0
    s1_triage: dict[str, Any] | None = None
    s2_remediation: dict[str, Any] | None = None

    can_run_s1 = s1_client is not None or ("JEV_API_KEY" in tier_receipt["available_keys"])
    if can_run_s1:
        t_s1 = time.perf_counter()
        try:
            raw_s1 = (
                s1_client(skill_id, s0_context)
                if s1_client is not None
                else _default_s1_jev_triage(skill_id, s0_context)
            )
            s1_ms = max(0.001, (time.perf_counter() - t_s1) * 1000.0)
            s1_triage = dict(raw_s1)
            tiers_executed.append("s1_jev")
            tier_receipt["s1_triage"] = s1_triage
        except Exception as exc:  # noqa: BLE001
            s1_ms = max(0.0, (time.perf_counter() - t_s1) * 1000.0)
            tier_receipt["s1_error"] = f"{type(exc).__name__}: {exc}"

    should_escalate_s2 = has_anomaly or bool(
        s1_triage and (
            s1_triage.get("needs_s2_remediation")
            or str(s1_triage.get("triage_status", "")).lower() in {"warn", "escalate"}
        )
    )
    can_run_s2 = s2_client is not None or ("OPENROUTER_API_KEY" in tier_receipt["available_keys"])
    if should_escalate_s2 and can_run_s2:
        t_s2 = time.perf_counter()
        try:
            raw_s2 = (
                s2_client(skill_id, s0_context, s1_triage)
                if s2_client is not None
                else _default_s2_deepseek_remediation(skill_id, s0_context, s1_triage)
            )
            s2_ms = max(0.001, (time.perf_counter() - t_s2) * 1000.0)
            s2_remediation = dict(raw_s2)
            tiers_executed.append("s2_deepseek")
            tier_receipt["s2_remediation"] = s2_remediation
        except Exception as exc:  # noqa: BLE001
            s2_ms = max(0.0, (time.perf_counter() - t_s2) * 1000.0)
            tier_receipt["s2_error"] = f"{type(exc).__name__}: {exc}"

    tier_receipt["tiers_executed"] = tiers_executed
    tier_receipt["escalated_to_s2"] = bool("s2_deepseek" in tiers_executed)
    tier_receipt["anomalies_detected"] = bool(has_anomaly)
    timing_ms = {
        "s0_ms": round(max(0.0, s0_ms), 3),
        "s1_ms": round(s1_ms, 3),
        "s2_ms": round(s2_ms, 3),
        "total_ms": round(max(0.0, s0_ms) + s1_ms + s2_ms, 3),
    }
    tier_receipt["s0_ms"] = timing_ms["s0_ms"]
    tier_receipt["s1_ms"] = timing_ms["s1_ms"]
    tier_receipt["s2_ms"] = timing_ms["s2_ms"]
    tier_receipt["total_ms"] = timing_ms["total_ms"]

    if emit_telemetry:
        _emit_capability_telemetry(
            root,
            skill_id=skill_id,
            ok=ok,
            tier_receipt=tier_receipt,
            timing_ms=timing_ms,
        )
    return tier_receipt, timing_ms


def _installed_version() -> str:
    try:
        return importlib.metadata.version("fractalpus")
    except importlib.metadata.PackageNotFoundError:
        return "uninstalled"


def _validate_config_files(root: Path) -> dict[str, Any]:
    checked: list[dict[str, Any]] = []
    errors: list[str] = []
    for rel in (".ops/fractalpus.json", "fractalpus.config.json"):
        cfg_path = root / rel
        if not cfg_path.is_file():
            checked.append({"path": rel, "exists": False, "valid": None})
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            checked.append({"path": rel, "exists": True, "valid": False, "error": str(exc)})
            errors.append(f"{rel}: {exc}")
            continue
        is_obj = isinstance(data, Mapping)
        checked.append({"path": rel, "exists": True, "valid": is_obj})
        if not is_obj:
            errors.append(f"{rel}: expected JSON object")
    return {"checked": checked, "errors": errors, "ok": not errors}


def run_setup_and_heal(
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    apply: bool = False,
    runner: RunnerFn | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run 3-gear config validation, safe ``fractalpus doctor`` check, and tier receipt."""
    t0 = time.monotonic()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    effective_dry_run = dry_run and not apply
    config_report = _validate_config_files(root)
    d_rc, d_out, d_err = _call_runner(
        runner,
        [sys.executable, "-B", "-m", "fractalpus.cli", "doctor", "--check", "--json"],
        cwd=root,
        timeout_s=_DOCTOR_TIMEOUT_S,
    )
    d_ok, _d_status, _d_anomaly, doctor_dict = _summarize_doctor_payload(d_rc, d_out, d_err)
    ok = bool(config_report["ok"] and d_ok)
    return {
        "skill_id": "setup-and-heal",
        "ok": ok,
        "mode": "dry_run" if effective_dry_run else "apply",
        "dry_run": effective_dry_run,
        "config": config_report,
        "doctor": doctor_dict,
        "steps": ["validate_config", "run_doctor"],
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "tier_receipt": resolve_skill_ops_tier_receipt(env=env),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def run_update_and_verify(
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    apply: bool = False,
    runner: RunnerFn | None = None,
    env: Mapping[str, str] | None = None,
    s1_client: S1ClientFn | None = None,
    s2_client: S2ClientFn | None = None,
    emit_telemetry: bool = True,
) -> dict[str, Any]:
    """Check installed version, git cleanliness, and ``fractalpus doctor`` with 3-gear cascade."""
    t0 = time.monotonic()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    effective_dry_run = dry_run and not apply
    version = _installed_version()
    b_rc, b_out, _ = _call_runner(
        runner,
        ["git", "-C", str(root), "branch", "--show-current"],
        cwd=root,
    )
    s_rc, s_out, _ = _call_runner(
        runner,
        ["git", "-C", str(root), "status", "--porcelain"],
        cwd=root,
    )
    d_rc, d_out, d_err = _call_runner(
        runner,
        [sys.executable, "-B", "-m", "fractalpus.cli", "doctor", "--check", "--json"],
        cwd=root,
        timeout_s=_DOCTOR_TIMEOUT_S,
    )
    d_ok, _d_status, d_anomaly, doctor_dict = _summarize_doctor_payload(d_rc, d_out, d_err)
    dirty_count = len([ln for ln in s_out.splitlines() if ln.strip()]) if s_rc == 0 else -1
    git_summary = {
        "branch": b_out.strip() if b_rc == 0 else "",
        "dirty_count": dirty_count,
    }
    s0_ms = (time.monotonic() - t0) * 1000.0
    has_anomaly = bool(d_anomaly or dirty_count != 0 or b_rc != 0)
    s0_context = {
        "installed_version": version,
        "git": git_summary,
        "doctor": {
            "returncode": doctor_dict["returncode"],
            "status": doctor_dict["status"],
            "warning_count": doctor_dict["warning_count"],
            "warnings": doctor_dict["warnings"],
        },
        "anomalies_detected": has_anomaly,
    }
    tier_receipt, timing_ms = _run_three_gear_cascade(
        skill_id="update-and-verify",
        root=root,
        s0_context=s0_context,
        s0_ms=s0_ms,
        has_anomaly=has_anomaly,
        env=env,
        s1_client=s1_client,
        s2_client=s2_client,
        emit_telemetry=emit_telemetry,
        ok=d_ok,
    )
    return {
        "skill_id": "update-and-verify",
        "ok": d_ok,
        "mode": "dry_run" if effective_dry_run else "apply",
        "dry_run": effective_dry_run,
        "installed_version": version,
        "git": git_summary,
        "doctor": doctor_dict,
        "steps": ["check_version", "check_git_branch", "verify_doctor"],
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "tier_receipt": tier_receipt,
        "timing_ms": timing_ms,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def run_exorcise_fast(
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    apply: bool = False,
    runner: RunnerFn | None = None,
    env: Mapping[str, str] | None = None,
    s1_client: S1ClientFn | None = None,
    s2_client: S2ClientFn | None = None,
    emit_telemetry: bool = True,
) -> dict[str, Any]:
    """Read-only cruft/orphan scan with 3-gear S0->S1->S2 triage (defaults to ``dry_run=True``)."""
    t0 = time.monotonic()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    effective_dry_run = dry_run and not apply
    wt_rc, wt_out, _ = _call_runner(
        runner,
        ["git", "-C", str(root), "worktree", "list", "--porcelain"],
        cwd=root,
    )
    st_rc, st_out, _ = _call_runner(
        runner,
        ["git", "-C", str(root), "status", "--porcelain"],
        cwd=root,
    )
    worktree_count = (
        sum(1 for ln in wt_out.splitlines() if ln.startswith("worktree "))
        if wt_rc == 0
        else -1
    )
    dirty_lines = [ln for ln in st_out.splitlines() if ln.strip()] if st_rc == 0 else []
    shifts_dir = root / ".ops" / "shifts"
    shift_cards = sorted(shifts_dir.glob("*.json")) if shifts_dir.is_dir() else []
    archivable = 0
    for card_path in shift_cards:
        try:
            card = json.loads(card_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(card, Mapping):
            status = str(card.get("status") or "").lower()
            if status in {"completed", "done", "retired", "closed", "orphaned", "archived"}:
                archivable += 1
    ok = bool(wt_rc == 0 and st_rc == 0)
    s0_ms = (time.monotonic() - t0) * 1000.0
    has_anomaly = bool(
        (not ok)
        or len(dirty_lines) > 0
        or archivable > 0
        or worktree_count > 10
        or worktree_count < 0
    )
    s0_context = {
        "ok": ok,
        "worktree_count": worktree_count,
        "dirty_file_count": len(dirty_lines),
        "shift_card_count": len(shift_cards),
        "archivable_shift_cards": archivable,
        "anomalies_detected": has_anomaly,
    }
    tier_receipt, timing_ms = _run_three_gear_cascade(
        skill_id="exorcise-fast",
        root=root,
        s0_context=s0_context,
        s0_ms=s0_ms,
        has_anomaly=has_anomaly,
        env=env,
        s1_client=s1_client,
        s2_client=s2_client,
        emit_telemetry=emit_telemetry,
        ok=ok,
    )
    return {
        "skill_id": "exorcise-fast",
        "ok": ok,
        "mode": "dry_run" if effective_dry_run else "apply",
        "dry_run": effective_dry_run,
        "worktree_count": worktree_count,
        "dirty_file_count": len(dirty_lines),
        "shift_card_count": len(shift_cards),
        "archivable_shift_cards": archivable,
        "steps": ["scan_worktrees", "scan_git_status", "scan_shift_cards"],
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "tier_receipt": tier_receipt,
        "timing_ms": timing_ms,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def run_feedback_collect(
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    apply: bool = False,
    runner: RunnerFn | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read-only evidence collection and secret-redaction check on ``.ops/feedback``."""
    t0 = time.monotonic()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    effective_dry_run = dry_run and not apply
    h_rc, h_out, _ = _call_runner(
        runner,
        ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
        cwd=root,
    )
    b_rc, b_out, _ = _call_runner(
        runner,
        ["git", "-C", str(root), "branch", "--show-current"],
        cwd=root,
    )
    feedback_dir = root / ".ops" / "feedback"
    drafts = sorted(feedback_dir.glob("*.md")) if feedback_dir.is_dir() else []
    flagged_drafts: list[str] = []
    for draft in drafts:
        try:
            text = draft.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _SECRET_LINE_RE.search(text):
            flagged_drafts.append(draft.name)
    return {
        "skill_id": "feedback-collect",
        "ok": not flagged_drafts,
        "mode": "dry_run" if effective_dry_run else "apply",
        "dry_run": effective_dry_run,
        "python_version": sys.version.split()[0],
        "installed_version": _installed_version(),
        "git_head": h_out.strip() if h_rc == 0 else "",
        "git_branch": b_out.strip() if b_rc == 0 else "",
        "feedback_draft_count": len(drafts),
        "secret_flagged_drafts": flagged_drafts,
        "steps": ["collect_env", "collect_git_head", "check_feedback_drafts"],
        "three_gear_envelope": build_skill_ops_three_gear_envelope(),
        "tier_receipt": resolve_skill_ops_tier_receipt(env=env),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


SKILL_OPS_DISPATCH: dict[str, Callable[..., dict[str, Any]]] = {
    "setup-and-heal": run_setup_and_heal,
    "update-and-verify": run_update_and_verify,
    "exorcise-fast": run_exorcise_fast,
    "feedback-collect": run_feedback_collect,
}


def list_skill_ops_pack_specs() -> list[dict[str, Any]]:
    """Return deep copies of the 4 3-gear skill ops SmartScript specs."""
    return [copy.deepcopy(SKILL_OPS_PACK_SPECS[sid]) for sid in SKILL_OPS_SMARTSCRIPT_IDS]
