"""Empirical cross-wave RSI telemetry aggregator for Fractalpus.

Pure Python 3.10+ standard library, zero external dependencies, cross-OS.

CLI usage:
    python -B scripts/rsi_metrics.py [--ops-dir PATH] [--format {text,json,md,html} | --json | --markdown] [--summary] [--out PATH] [--min-samples N]
    python -B scripts/rsi_metrics.py --self-test

Exit codes:
    0  Report generated successfully.
    2  Invalid CLI arguments or missing/unreadable ops directory.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import difflib
import fnmatch
import hashlib
import html as _html
import importlib.util
import json
import math
import os
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping

# Step count pattern found in SHIFT_HANDOFF.json trigger_reasons (e.g. "steps=163 >= 160").
_STEPS_REASON_RE = re.compile(r"\bsteps\s*=\s*(\d+)\b", re.IGNORECASE)
_WAVE_DIR_RE = re.compile(r"^wave[-_]?\d+.*$", re.IGNORECASE)
_NON_WAVE_TOP_DIRS: frozenset[str] = frozenset({"shifts", "briefs", "blackboard", "logs", "tmp"})

# Role/slot keywords used ONLY for the explicitly labeled ops-to-strategy conversation proxy.
_OPS_ROLES: frozenset[str] = frozenset({
    "chief_of_staff",
    "hygiene",
    "ci",
    "release",
    "packaging",
    "docs",
    "chore",
    "triage",
    "integrator",
    "qa",
    "ops",
    "verifier",
})
_STRATEGY_ROLES: frozenset[str] = frozenset({
    "coordinator",
    "architect",
    "researcher",
    "research",
    "recon",
    "planner",
    "scout",
})
_OPS_HINT_TOKENS: tuple[str, ...] = (
    "hygiene",
    "ci_release",
    "ci-",
    "packaging",
    "runtime_qa",
    "docs",
    "chore",
    "triage",
    "hotfix",
    "chief_of_staff",
    "integrator",
    "verifier",
    "release",
    "install",
    "upgrade",
)
_CI_FAIL_TEXT_RE = re.compile(
    r"(?:\bci\b.{0,40}\b(?:fail|failed|red|error|broken|bug)\b|\b(?:fail|failed|red|broken)\b.{0,40}\bci\b)",
    re.IGNORECASE,
)
_WINDOWS_CI_TEXT_RE = re.compile(r"\bwindows\b.{0,40}\b(?:ci|winerror|symlink|bom|fail|red)\b", re.IGNORECASE)
_PACKAGING_TEXT_RE = re.compile(r"\b(?:pyproject\.toml|manifest\.in|wheel|sdist|packaging|setuptools)\b", re.IGNORECASE)

_DEFAULT_MIN_SAMPLES: int = 3
_SCORECARD_DOWNGRADE_MIN_TELEMETRY: int = 5
_DEFAULT_BRAIN_DIR: Path = Path.home() / ".gemini" / "antigravity" / "brain"
_UUID_CID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_WAVE_NUM_RE = re.compile(r"wave[-_]?(\d+)", re.IGNORECASE)
_THIRD_PARTY_LLAMA_RE = re.compile(r"(?:^|[-_\s])llama[-_]?(?:l)?3(?:$|[-_\s\d])", re.IGNORECASE)
_COMPLETED_STATUSES: frozenset[str] = frozenset({"completed", "done", "succeeded", "success"})
_FAILED_OR_BLOCKED_STATUSES: frozenset[str] = frozenset({
    "failed",
    "error",
    "blocked",
    "timeout",
    "aborted",
    "cancelled",
    "canceled",
})
_TERMINAL_STATUSES: frozenset[str] = _COMPLETED_STATUSES | _FAILED_OR_BLOCKED_STATUSES
_EXPLICIT_LEVELS: frozenset[str] = frozenset({"L0", "L1", "L2", "L3"})
_LIGHTWEIGHT_ROLES: frozenset[str] = frozenset({
    "chief_of_staff",
    "researcher",
    "research",
    "recon",
    "scout",
    "verifier",
    "skeptic",
    "hygiene",
    "docs",
    "chore",
    "qa",
})
_TIER_COST_RANK: dict[str, int] = {
    "l3_subagent": 0,
    "l3": 0,
    "worker": 0,
    "l2": 1,
    "l1": 2,
    "l0": 3,
}
_TIER_COST_UNITS: dict[str, int] = {
    "l0": 8,
    "l1": 4,
    "l2": 2,
    "l3": 1,
    "l3_subagent": 1,
    "worker": 1,
}
_LEVEL_BASE_DEPTH: dict[str, int] = {
    "L0": 0,
    "L1": 1,
    "L2": 2,
    "L3": 3,
    "WORKER": 3,
}
_VERIFIER_ROLES: frozenset[str] = frozenset({"verifier", "skeptic"})
_L3_TOKEN_RE = re.compile(r"(?:^|[-_\s])l3(?:$|[-_\s])", re.IGNORECASE)
_L3_SUBAGENT_TOKEN_RE = re.compile(r"(?:^|[-_\s])l3[-_]?subagent(?:$|[-_\s])", re.IGNORECASE)
_SCORECARD_HIGH_SUCCESS: float = 0.85
_SCORECARD_LOW_SUCCESS: float = 0.60
_SCORECARD_HIGH_COMPACTION_RATE: float = 1.5
_SCORECARD_HIGH_HANDOFF_RATE: float = 0.5
_SCORECARD_LIGHT_STEPS_MAX: float = 60.0
_SCORECARD_LIGHT_COST_MAX: float = 0.50


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: Any) -> _dt.datetime | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = _dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt.astimezone(_dt.timezone.utc)


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _is_finite_nonneg_number(val: Any) -> bool:
    return _is_number(val) and math.isfinite(float(val)) and float(val) >= 0.0


def _norm_level(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    s = raw.strip().upper()
    if s in {"L0", "L1", "L2", "L3"}:
        return s
    if s == "WORKER":
        return "WORKER"
    return s


def _norm_role(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip().lower().replace("-", "_").replace(" ", "_")


def _classify_model_tier(model: str, level: str = "") -> str:
    """Map an explicit model slug (and optional level) to a tier without fabricating missing values."""
    if not model:
        return "unknown"
    m = model.strip().lower()
    if "neon-high" in m or "neon_high" in m or "neon-xhigh" in m:
        return "l0"
    if "neon-medium" in m or "neon-low" in m or "neon_medium" in m or "neon_low" in m:
        return "l1"
    if "helium-high" in m or "helium_high" in m:
        return "l2"
    if "helium-medium" in m or "helium-low" in m or "helium_medium" in m or "helium_low" in m:
        if _norm_level(level) == "L3":
            return "l3"
        return "worker"
    if "astra" in m:
        return "peer_sniper"
    # P1-E8: Exclude third-party model families like llama-l3-8b / llama3 from Fractalpus L3 tier.
    if _THIRD_PARTY_LLAMA_RE.search(m):
        return "other"
    if _L3_SUBAGENT_TOKEN_RE.search(m):
        return "l3_subagent"
    if _L3_TOKEN_RE.search(m):
        return "l3"
    return "other"


def _load_json_file(path: Path, warnings: list[str], ops_dir: Path) -> Any | None:
    try:
        rel = _rel_label(path, ops_dir)
    except ValueError:
        rel = path.name
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        warnings.append(f"unreadable_file: {rel} ({exc.__class__.__name__})")
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        warnings.append(f"malformed_json: {rel} (line {exc.lineno}, col {exc.colno})")
        return None


def _unlinked_cid(path: Path, ops_dir: Path, file_wave: str, slot_fb: str, extra: str = "") -> str:
    """Build a collision-free synthetic CID for unlinked artifacts using a sha256 path hash."""
    try:
        rel = _rel_label(path, ops_dir)
    except ValueError:
        rel = path.name
    raw_key = f"{rel}:{extra}" if extra else rel
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:8]
    return f"unlinked:{file_wave}:{slot_fb}:{digest}"


def _is_valid_uuid_cid(cid: str) -> bool:
    return bool(cid and _UUID_CID_RE.match(cid))


def _rel_label(path: Path, ops_dir: Path) -> str:
    return path.resolve().relative_to(ops_dir.resolve()).as_posix()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".rsi_metrics_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                return
            except PermissionError as exc:
                last_exc = exc
                time.sleep(0.05 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _infer_wave_from_path(path: Path, ops_dir: Path) -> str:
    try:
        rel_parts = path.resolve().relative_to(ops_dir.resolve()).parts
    except ValueError:
        return "root"
    if len(rel_parts) >= 2:
        top = rel_parts[0]
        if top.lower() in _NON_WAVE_TOP_DIRS:
            return "root"
        return top
    return "root"


def _infer_wave_from_output_dir(output_dir: str, ops_dir: Path) -> str:
    if not output_dir:
        return ""
    norm = output_dir.replace("\\", "/").strip("/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return ""

    ops_name = ops_dir.name.lower()
    for idx, part in enumerate(parts):
        if part.lower() == ops_name and idx + 1 < len(parts):
            nxt = parts[idx + 1]
            if nxt.lower() in _NON_WAVE_TOP_DIRS:
                return "root"
            if idx + 2 < len(parts) or _WAVE_DIR_RE.match(nxt):
                return nxt
            return "root"

    for part in parts:
        if _WAVE_DIR_RE.match(part):
            return part
        if part.lower() == "shifts":
            return "root"
    return ""


def _load_sibling_module(module_name: str) -> Any:
    """Load a sibling module from this script's directory without mutating sys.path."""
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    target = Path(__file__).resolve().parent / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(module_name, target)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load sibling module {module_name} from {target}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


def _load_config_loader() -> Any | None:
    """Import sibling config_loader module if available."""
    try:
        return _load_sibling_module("config_loader")
    except Exception:
        return None


def _resolve_default_ops_dir() -> Path | None:
    """Resolve ops runtime dir via sibling config_loader if available."""
    config_loader = _load_config_loader()
    if config_loader is None:
        return None
    try:
        cfg = config_loader.load_config(Path.cwd())
        paths = config_loader.resolve_paths(Path.cwd(), cfg)
        raw = str(paths.get("ops_runtime_dir") or "").strip()
        return Path(raw) if raw else None
    except Exception:
        return None


def _is_registry_or_manifest_name(name: str) -> bool:
    low = name.lower()
    return fnmatch.fnmatchcase(low, "*registry*.json") or fnmatch.fnmatchcase(low, "manifest*.json")


def _new_record(cid: str) -> dict[str, Any]:
    return {
        "conversation_id": cid,
        "slot": "",
        "title": "",
        "wave": "",
        "wave_explicit": False,
        "level": "",
        "role": "",
        "composable_role": "",
        "model": "",
        "model_source": "none",
        "launch_utc": "",
        "created_utc": "",
        "completed_utc": "",
        "handoff_utc": "",
        "status": "",
        "parent_conversation_id": "",
        "epic_issue": "",
        "goal_id": "",
        "ticket_issue": "",
        "issues": [],
        "has_done": False,
        "has_handoff": False,
        "has_pcp_card": False,
        "has_registry": False,
        "gh_issue_updated": None,
        "pr_url": "",
        "trigger_level": "",
        "trigger_reasons": [],
        "steps": None,
        "step_source": "none",
        "ops_steps": None,
        "strategy_steps": None,
        "compactions": None,
        "compaction_source": "none",
        "cost_usd": None,
        "tokens": None,
        "token_estimate": None,
        "token_estimate_source": "none",
        "has_transcript": False,
        "transcript_backfilled": False,
        "transcript_exit_codes": 0,
        "error_message_count": 0,
        "ci_caught": None,
        "ci_failed": None,
        "ci_passed": None,
        "accepted": None,
        "verification_passed": None,
        "verified": None,
        "verification_status": "",
        "wrong_effects": None,
        "reopens": None,
        "human_interventions": None,
        "open_tensions": [],
        "unresolved_tensions": [],
        "verified_receipts": [],
        "tags": [],
        "l3_children_count": None,
        "l3_subagents_count": None,
        "independent_verifier_used": None,
        "delegation_mode": "",
        "tier_escalated": None,
        "role_override_applied": None,
        "mast_failure_buckets": {},
    }


def _set_wave(rec: dict[str, Any], wave: str, *, explicit: bool = False) -> None:
    if not wave:
        return
    if wave != "root":
        rec["wave"] = wave
        rec["wave_explicit"] = True
    elif not rec["wave"]:
        rec["wave"] = "root"
        rec["wave_explicit"] = explicit


def _merge_unique_str_list(target: list[str], values: Any) -> None:
    if not isinstance(values, list):
        return
    seen = set(target)
    for item in values:
        if isinstance(item, str):
            s = item.strip()
            if s and s not in seen:
                target.append(s)
                seen.add(s)


def _merge_unique_int_list(target: list[int], values: Any) -> None:
    if not isinstance(values, list):
        return
    seen = set(target)
    for item in values:
        if isinstance(item, int) and not isinstance(item, bool) and item not in seen:
            target.append(item)
            seen.add(item)


def _extract_steps_from_reasons(reasons: list[str]) -> int | None:
    for text in reasons:
        m = _STEPS_REASON_RE.search(text)
        if m:
            return int(m.group(1))
    return None


def _merge_mast_buckets(target: dict[str, int], data: dict[str, Any]) -> None:
    raw_map = data.get("mast_failure_buckets")
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            key = str(k).strip()
            if key and isinstance(v, int) and not isinstance(v, bool) and v > 0:
                target[key] = max(target.get(key, 0), v)
    elif isinstance(raw_map, list):
        for item in raw_map:
            if isinstance(item, str) and item.strip():
                key = item.strip()
                target[key] = target.get(key, 1)
    for list_key in ("mast_tags", "failure_buckets"):
        raw_list = data.get(list_key)
        if isinstance(raw_list, list):
            for item in raw_list:
                if isinstance(item, str) and item.strip():
                    key = item.strip()
                    target[key] = target.get(key, 1)
    for str_key in ("mast_failure_bucket", "failure_bucket", "mast_tag"):
        raw_str = data.get(str_key)
        if isinstance(raw_str, str) and raw_str.strip():
            key = raw_str.strip()
            target[key] = target.get(key, 1)


def _parse_nonneg_int_strict(value: Any) -> int | None:
    """Parse a non-negative integer while strictly rejecting booleans."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    return None


def _canonicalize_goal_id(raw: Any) -> str:
    """Canonicalize issue/epic/goal identifiers so aliases deduplicate to one goal key."""
    if isinstance(raw, bool) or raw is None:
        return ""
    rem = str(raw).strip().lower()
    while rem:
        if rem.startswith("issue:"):
            rem = rem[6:].strip()
        elif rem.startswith("epic:"):
            rem = rem[5:].strip()
        elif rem.startswith("goal:"):
            rem = rem[5:].strip()
        elif rem.startswith("#"):
            rem = rem[1:].strip()
        else:
            break
    if not rem:
        return ""
    if rem.isdigit():
        return f"goal:{int(rem)}"
    return f"goal:{rem}"


def _is_accepted_goal_record(rec: Mapping[str, Any]) -> bool:
    """Return True only when a record is a completed DONE without negative acceptance signals."""
    if not rec.get("has_done"):
        return False
    status = str(rec.get("status") or "").strip().lower()
    if status not in _COMPLETED_STATUSES:
        return False
    if rec.get("ci_passed") is False:
        return False
    if rec.get("accepted") is False:
        return False
    if rec.get("verification_passed") is False:
        return False
    if rec.get("verified") is False:
        return False
    ver_status = str(rec.get("verification_status") or "").strip().lower()
    if ver_status in {"fail", "failed", "error", "rejected", "blocked", "skipped", "unverified"}:
        return False
    return True


def _extract_canonical_goals(rec: Mapping[str, Any]) -> set[str]:
    """Extract canonicalized goal keys from issues, falling back to goal_id or epic_issue."""
    issues = rec.get("issues") or []
    if issues:
        return {g for item in issues if (g := _canonicalize_goal_id(item))}
    goal_key = _canonicalize_goal_id(rec.get("goal_id"))
    if goal_key:
        return {goal_key}
    epic_key = _canonicalize_goal_id(rec.get("epic_issue"))
    if epic_key:
        return {epic_key}
    return set()


def _apply_optional_telemetry(rec: dict[str, Any], data: dict[str, Any]) -> None:
    if _is_finite_nonneg_number(data.get("steps")) and rec["step_source"] != "explicit":
        val = float(data["steps"])
        rec["steps"] = int(val) if val.is_integer() else val
        rec["step_source"] = "explicit"
    if _is_finite_nonneg_number(data.get("ops_steps")) and rec["ops_steps"] is None:
        rec["ops_steps"] = float(data["ops_steps"])
    if _is_finite_nonneg_number(data.get("strategy_steps")) and rec["strategy_steps"] is None:
        rec["strategy_steps"] = float(data["strategy_steps"])
    if _is_finite_nonneg_number(data.get("compactions")) and rec["compaction_source"] != "explicit":
        rec["compactions"] = float(data["compactions"])
        rec["compaction_source"] = "explicit"
    if _is_finite_nonneg_number(data.get("cost_usd")) and rec["cost_usd"] is None:
        rec["cost_usd"] = float(data["cost_usd"])
    if rec["tokens"] is None:
        tok_val: float | None = None
        if _is_finite_nonneg_number(data.get("total_tokens")):
            tok_val = float(data["total_tokens"])
        elif _is_finite_nonneg_number(data.get("tokens")):
            tok_val = float(data["tokens"])
        else:
            has_in = _is_finite_nonneg_number(data.get("input_tokens"))
            has_out = _is_finite_nonneg_number(data.get("output_tokens"))
            if has_in or has_out:
                tok_val = (float(data["input_tokens"]) if has_in else 0.0) + (
                    float(data["output_tokens"]) if has_out else 0.0
                )
        if tok_val is not None:
            rec["tokens"] = int(tok_val) if tok_val.is_integer() else tok_val
    if isinstance(data.get("ci_caught"), bool) and rec["ci_caught"] is None:
        rec["ci_caught"] = data["ci_caught"]
    if isinstance(data.get("ci_failed"), bool) and rec["ci_failed"] is None:
        rec["ci_failed"] = data["ci_failed"]
    if isinstance(data.get("ci_passed"), bool) and rec["ci_passed"] is None:
        rec["ci_passed"] = data["ci_passed"]

    if isinstance(data.get("goal_id"), str) and data["goal_id"].strip() and not rec.get("goal_id"):
        rec["goal_id"] = data["goal_id"].strip()

    for plural_key, singular_key in (
        ("wrong_effects", "wrong_effect"),
        ("reopens", "reopened"),
        ("human_interventions", "human_intervention"),
    ):
        parsed_cnt = _parse_nonneg_int_strict(data.get(plural_key))
        if parsed_cnt is not None:
            prev = rec.get(plural_key)
            rec[plural_key] = max(prev, parsed_cnt) if isinstance(prev, int) and not isinstance(prev, bool) else parsed_cnt
        elif isinstance(data.get(singular_key), bool):
            flag_val = 1 if data[singular_key] else 0
            prev = rec.get(plural_key)
            rec[plural_key] = max(prev, flag_val) if isinstance(prev, int) and not isinstance(prev, bool) else flag_val

    for acc_key in ("accepted", "verification_passed", "verified"):
        if isinstance(data.get(acc_key), bool) and rec.get(acc_key) is None:
            rec[acc_key] = data[acc_key]
    ver_status = data.get("verification_status")
    if isinstance(ver_status, str) and ver_status.strip() and not rec.get("verification_status"):
        rec["verification_status"] = ver_status.strip().lower()

    for count_key in ("l3_children_count", "l3_subagents_count"):
        raw_cnt = data.get(count_key)
        if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool) and raw_cnt >= 0:
            prev = rec.get(count_key)
            rec[count_key] = max(prev, raw_cnt) if isinstance(prev, int) else raw_cnt
    if isinstance(data.get("independent_verifier_used"), bool):
        if rec["independent_verifier_used"] is None or data["independent_verifier_used"]:
            rec["independent_verifier_used"] = data["independent_verifier_used"]
    dm = data.get("delegation_mode")
    if isinstance(dm, str) and dm.strip() and not rec["delegation_mode"]:
        rec["delegation_mode"] = dm.strip().lower()

    # Optional PILOT/MAST routing telemetry.
    if isinstance(data.get("tier_escalated"), bool) and rec["tier_escalated"] is None:
        rec["tier_escalated"] = data["tier_escalated"]
    elif isinstance(data.get("model_escalated"), bool) and rec["tier_escalated"] is None:
        rec["tier_escalated"] = data["model_escalated"]
    elif isinstance(data.get("escalated_from_tier"), str) and data["escalated_from_tier"].strip() and rec["tier_escalated"] is None:
        rec["tier_escalated"] = True

    if isinstance(data.get("role_override_applied"), bool) and rec["role_override_applied"] is None:
        rec["role_override_applied"] = data["role_override_applied"]
    elif isinstance(data.get("override_applied"), bool) and rec["role_override_applied"] is None:
        rec["role_override_applied"] = data["override_applied"]
    elif "role_override" in data and data["role_override"] is not None and rec["role_override_applied"] is None:
        ro_val = data["role_override"]
        if isinstance(ro_val, bool):
            rec["role_override_applied"] = ro_val
        elif isinstance(ro_val, str) and ro_val.strip():
            rec["role_override_applied"] = True

    _merge_mast_buckets(rec["mast_failure_buckets"], data)


def _set_status_with_precedence(rec: dict[str, Any], raw_status: Any) -> None:
    """Update status without allowing a non-terminal status to overwrite a terminal status."""
    if not isinstance(raw_status, str):
        return
    new_status = raw_status.strip().lower()
    if not new_status:
        return
    cur_status = str(rec.get("status") or "").strip().lower()
    if not cur_status or cur_status not in _TERMINAL_STATUSES or new_status in _TERMINAL_STATUSES:
        rec["status"] = new_status


def _set_level_with_precedence(rec: dict[str, Any], raw_level: Any) -> None:
    """Update level without allowing an empty/inferred level to overwrite an explicit L0..L3 level."""
    lvl = _norm_level(raw_level)
    if not lvl:
        return
    cur = _norm_level(rec.get("level"))
    if not cur or (cur not in _EXPLICIT_LEVELS and lvl in _EXPLICIT_LEVELS):
        rec["level"] = lvl


def _merge_records(dst: dict[str, Any], src: dict[str, Any]) -> None:
    """Conservatively merge telemetry from a near-miss duplicate record into the canonical record."""
    for flag in ("has_done", "has_handoff", "has_pcp_card", "has_registry"):
        dst[flag] = bool(dst.get(flag)) or bool(src.get(flag))
    _set_status_with_precedence(dst, src.get("status"))
    _set_level_with_precedence(dst, src.get("level"))

    for key in (
        "slot",
        "title",
        "role",
        "composable_role",
        "parent_conversation_id",
        "epic_issue",
        "goal_id",
        "ticket_issue",
        "pr_url",
        "trigger_level",
        "delegation_mode",
        "verification_status",
    ):
        if not dst.get(key) and src.get(key):
            dst[key] = src[key]

    if src.get("wave_explicit") and not dst.get("wave_explicit") and src.get("wave"):
        dst["wave"] = src["wave"]
        dst["wave_explicit"] = True
    elif not dst.get("wave") and src.get("wave"):
        dst["wave"] = src["wave"]

    # Model precedence: effective_model_arg wins over fallback sources.
    if src.get("model"):
        if src.get("model_source") == "effective_model_arg" and dst.get("model_source") != "effective_model_arg":
            dst["model"] = src["model"]
            dst["model_source"] = "effective_model_arg"
        elif dst.get("model_source") == "none":
            dst["model"] = src["model"]
            dst["model_source"] = src.get("model_source") or "model"

    # Timestamps: earliest start, latest end.
    for start_key in ("launch_utc", "created_utc"):
        s_dt = _parse_iso_utc(src.get(start_key))
        d_dt = _parse_iso_utc(dst.get(start_key))
        if s_dt is not None and (d_dt is None or s_dt < d_dt):
            dst[start_key] = src[start_key]
    for end_key in ("completed_utc", "handoff_utc"):
        s_dt = _parse_iso_utc(src.get(end_key))
        d_dt = _parse_iso_utc(dst.get(end_key))
        if s_dt is not None and (d_dt is None or s_dt > d_dt):
            dst[end_key] = src[end_key]

    _merge_unique_int_list(dst["issues"], src.get("issues"))
    for list_key in ("trigger_reasons", "open_tensions", "unresolved_tensions", "verified_receipts", "tags"):
        _merge_unique_str_list(dst[list_key], src.get(list_key))

    # Numeric telemetry: explicit > transcript > trigger_reason > none.
    src_rank = {"explicit": 3, "transcript": 2, "trigger_reason": 1, "none": 0}
    if src.get("steps") is not None:
        if dst.get("steps") is None or src_rank.get(str(src.get("step_source")), 0) > src_rank.get(str(dst.get("step_source")), 0):
            dst["steps"] = src["steps"]
            dst["step_source"] = src.get("step_source") or "explicit"
    if src.get("compactions") is not None:
        if dst.get("compactions") is None or src_rank.get(str(src.get("compaction_source")), 0) > src_rank.get(str(dst.get("compaction_source")), 0):
            dst["compactions"] = src["compactions"]
            dst["compaction_source"] = src.get("compaction_source") or "explicit"
    for num_key in ("ops_steps", "strategy_steps", "cost_usd", "tokens"):
        if dst.get(num_key) is None and src.get(num_key) is not None:
            dst[num_key] = src[num_key]
    if dst.get("token_estimate") is None and src.get("token_estimate") is not None:
        dst["token_estimate"] = src["token_estimate"]
        dst["token_estimate_source"] = src.get("token_estimate_source") or "none"

    for bool_key in (
        "gh_issue_updated",
        "ci_caught",
        "ci_failed",
        "ci_passed",
        "accepted",
        "verification_passed",
        "verified",
        "tier_escalated",
        "role_override_applied",
    ):
        if dst.get(bool_key) is None and isinstance(src.get(bool_key), bool):
            dst[bool_key] = src[bool_key]
    if isinstance(src.get("independent_verifier_used"), bool):
        if dst.get("independent_verifier_used") is None or src["independent_verifier_used"]:
            dst["independent_verifier_used"] = src["independent_verifier_used"]

    for cnt_key in ("l3_children_count", "l3_subagents_count", "wrong_effects", "reopens", "human_interventions"):
        s_val = src.get(cnt_key)
        d_val = dst.get(cnt_key)
        if isinstance(s_val, int) and not isinstance(s_val, bool):
            dst[cnt_key] = max(d_val, s_val) if isinstance(d_val, int) and not isinstance(d_val, bool) else s_val

    for bkey, bval in (src.get("mast_failure_buckets") or {}).items():
        if isinstance(bval, int) and bval > 0:
            dst["mast_failure_buckets"][bkey] = max(dst["mast_failure_buckets"].get(bkey, 0), bval)


def _dedupe_near_miss_truncated_cids(
    records: dict[str, dict[str, Any]],
    warnings: list[str],
) -> None:
    """Conservatively reconcile malformed/truncated CID typos sharing the exact same (wave, slot).

    Never merges two distinct valid 36-char UUIDs in the same slot (e.g. shift rotations).
    """
    groups: dict[tuple[str, str], list[str]] = {}
    for cid, rec in records.items():
        if cid.startswith("unlinked:"):
            continue
        wave = str(rec.get("wave") or "").strip()
        slot = str(rec.get("slot") or "").strip()
        if not wave or not slot:
            continue
        groups.setdefault((wave, slot), []).append(cid)

    to_delete: list[str] = []
    for (wave, slot), cids in sorted(groups.items()):
        if len(cids) < 2:
            continue
        valid_cids = [c for c in cids if _is_valid_uuid_cid(c)]
        invalid_cids = [c for c in cids if not _is_valid_uuid_cid(c)]
        if not valid_cids or not invalid_cids:
            continue
        for bad_cid in sorted(invalid_cids):
            bad_rec = records.get(bad_cid)
            if bad_rec is None:
                continue
            bad_parent = str(bad_rec.get("parent_conversation_id") or "").strip()
            bad_epic = str(bad_rec.get("epic_issue") or "").strip()
            best_cid: str | None = None
            best_score = -1.0
            for good_cid in sorted(valid_cids):
                good_rec = records[good_cid]
                good_parent = str(good_rec.get("parent_conversation_id") or "").strip()
                good_epic = str(good_rec.get("epic_issue") or "").strip()
                ratio = difflib.SequenceMatcher(None, bad_cid.lower(), good_cid.lower()).ratio()
                same_parent = bool(bad_parent and good_parent and bad_parent == good_parent)
                same_epic = bool(bad_epic and good_epic and bad_epic == good_epic)
                if ratio >= 0.90 or same_parent or same_epic:
                    score = ratio + (0.05 if same_parent else 0.0) + (0.02 if same_epic else 0.0)
                    if score > best_score:
                        best_score = score
                        best_cid = good_cid
            if best_cid is not None:
                _merge_records(records[best_cid], bad_rec)
                to_delete.append(bad_cid)
                warnings.append(f"merged_truncated_cid: {bad_cid} -> {best_cid} (wave={wave}, slot={slot})")

    for bad_cid in to_delete:
        records.pop(bad_cid, None)


def _extract_nonzero_exit_code_count(entry: dict[str, Any]) -> int:
    """Count non-zero numeric exit_code markers in a transcript entry."""
    count = 0
    raw_ec = entry.get("exit_code")
    if isinstance(raw_ec, int) and not isinstance(raw_ec, bool) and raw_ec != 0:
        count += 1
    for sub_key in ("result", "metadata", "command_result"):
        sub = entry.get(sub_key)
        if isinstance(sub, dict):
            sub_ec = sub.get("exit_code")
            if isinstance(sub_ec, int) and not isinstance(sub_ec, bool) and sub_ec != 0:
                count += 1
    return count


def _parse_transcript_jsonl(transcript_path: Path, warnings: list[str], label: str) -> dict[str, Any] | None:
    """Parse Antigravity transcript.jsonl for honesty-ladder telemetry backfill."""
    try:
        raw_text = transcript_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        warnings.append(f"unreadable_transcript: {label} ({exc.__class__.__name__})")
        return None

    total_entries = 0
    malformed_lines = 0
    planner_responses = 0
    max_step_index: int | None = None
    compactions = 0
    error_messages = 0
    nonzero_exit_codes = 0
    has_explicit_tokens = False
    explicit_tokens_sum = 0.0
    total_chars = 0
    model_seen = ""

    for line in raw_text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            entry = json.loads(s)
        except json.JSONDecodeError:
            malformed_lines += 1
            continue
        if not isinstance(entry, dict):
            continue
        total_entries += 1
        total_chars += len(s)

        etype = str(entry.get("type") or "").strip().upper()
        if etype == "PLANNER_RESPONSE":
            planner_responses += 1
        elif etype == "CHECKPOINT":
            compactions += 1
        elif etype == "ERROR_MESSAGE":
            error_messages += 1

        si = entry.get("step_index")
        if isinstance(si, int) and not isinstance(si, bool) and si >= 0:
            if max_step_index is None or si > max_step_index:
                max_step_index = si

        nonzero_exit_codes += _extract_nonzero_exit_code_count(entry)

        if not model_seen and isinstance(entry.get("model"), str) and entry["model"].strip():
            model_seen = entry["model"].strip()

        has_in = _is_finite_nonneg_number(entry.get("input_tokens"))
        has_out = _is_finite_nonneg_number(entry.get("output_tokens"))
        if has_in or has_out:
            has_explicit_tokens = True
            explicit_tokens_sum += (float(entry["input_tokens"]) if has_in else 0.0) + (
                float(entry["output_tokens"]) if has_out else 0.0
            )

    if malformed_lines > 0:
        warnings.append(f"malformed_transcript_lines: {label} (count={malformed_lines})")

    if planner_responses > 0:
        steps = planner_responses
    elif max_step_index is not None:
        steps = max_step_index + 1
    else:
        steps = total_entries

    if has_explicit_tokens:
        token_estimate: int | float = int(explicit_tokens_sum) if explicit_tokens_sum.is_integer() else round(explicit_tokens_sum, 2)
        token_estimate_source = "transcript_tokens"
    else:
        token_estimate = total_chars // 4
        token_estimate_source = "estimated_char4"

    return {
        "steps": steps,
        "compactions": compactions,
        "token_estimate": token_estimate,
        "token_estimate_source": token_estimate_source,
        "error_message_count": error_messages,
        "transcript_exit_codes": nonzero_exit_codes,
        "model": model_seen,
    }


def _is_helium_low_model(model: Any) -> bool:
    """Return True when an explicit model slug targets the helium-low tier."""
    if not isinstance(model, str):
        return False
    norm = model.strip().lower()
    return "helium-low" in norm or "helium_low" in norm


def compute_efficiency_metrics(
    records: list[dict[str, Any]],
    *,
    preinvocation_samples: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute v1.5.0 efficiency telemetry gauges from conversation records.

    Returns:
      - tool_calls_per_turn: average parallel tool calls per assistant turn (None if unavailable).
      - helium_low_pass_rate: completed / terminal for helium-low tier (None if no terminal samples).
      - low_tier_rework_rate: fraction of helium-low terminal runs requiring rework/escalation.
      - preinvocation_chars: total, count, avg, and delta character gauge for PreInvocation hooks.
    """
    total_tool_calls = 0.0
    total_turns = 0.0
    for rec in records:
        tc = rec.get("tool_calls")
        if _is_finite_nonneg_number(tc):
            total_tool_calls += float(tc)
        elif isinstance(rec.get("tool_calls_count"), (int, float)) and _is_finite_nonneg_number(rec.get("tool_calls_count")):
            total_tool_calls += float(rec["tool_calls_count"])
        turns = rec.get("assistant_turns")
        if not _is_finite_nonneg_number(turns):
            turns = rec.get("turns")
        if not _is_finite_nonneg_number(turns):
            turns = rec.get("steps")
        if _is_finite_nonneg_number(turns):
            total_turns += float(turns)
    tool_calls_per_turn: float | None = round(total_tool_calls / total_turns, 4) if total_turns > 0 else None

    hl_terminal = 0
    hl_completed = 0
    hl_rework = 0
    for rec in records:
        if not _is_helium_low_model(rec.get("model")):
            continue
        status = str(rec.get("status") or "").strip().lower()
        if status not in _TERMINAL_STATUSES:
            continue
        hl_terminal += 1
        if status in _COMPLETED_STATUSES:
            hl_completed += 1
        reworked = (
            rec.get("tier_escalated") is True
            or status in _FAILED_OR_BLOCKED_STATUSES
            or int(rec.get("error_message_count") or 0) > 0
            or int(rec.get("transcript_exit_codes") or 0) > 0
        )
        if reworked:
            hl_rework += 1

    helium_low_pass_rate: float | None = round(hl_completed / hl_terminal, 4) if hl_terminal > 0 else None
    low_tier_rework_rate: float | None = round(hl_rework / hl_terminal, 4) if hl_terminal > 0 else None

    samples = preinvocation_samples or []
    pre_total = 0
    pre_delta = 0
    pre_count = 0
    per_hook: dict[str, int] = {}
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        chars_raw = sample.get("chars")
        if not _is_finite_nonneg_number(chars_raw):
            continue
        chars = int(chars_raw)
        hook_name = str(sample.get("hook") or "unknown").strip() or "unknown"
        pre_total += chars
        pre_count += 1
        per_hook[hook_name] = per_hook.get(hook_name, 0) + chars
        delta_raw = sample.get("delta")
        if isinstance(delta_raw, (int, float)) and not isinstance(delta_raw, bool) and math.isfinite(float(delta_raw)):
            pre_delta += int(delta_raw)

    preinvocation_chars: dict[str, Any] = {
        "total_chars": pre_total,
        "count": pre_count,
        "avg_chars": round(pre_total / pre_count, 2) if pre_count > 0 else 0.0,
        "delta_chars": pre_delta,
        "per_hook": per_hook,
    }

    return {
        "tool_calls_per_turn": tool_calls_per_turn,
        "helium_low_pass_rate": helium_low_pass_rate,
        "helium_low_terminal_count": hl_terminal,
        "helium_low_completed_count": hl_completed,
        "low_tier_rework_rate": low_tier_rework_rate,
        "preinvocation_chars": preinvocation_chars,
    }


def _derive_mast_failure_buckets(rec: dict[str, Any]) -> None:
    """Deterministically populate canonical MAST buckets (FM-1.1..FM-3.3) from observable signals.

    Explicitly recorded DONE.json buckets are always preserved.
    Taxonomy mapping:
      FM-1.1: Spec/metadata gap (unlinked synthetic conversation_id).
      FM-1.3: Step repetition / excessive compactions (>= 3 compactions).
      FM-1.5: Unaware of termination (timeout, or red handoff without DONE).
      FM-2.3: Task derailment (blocked, aborted, cancelled, or canceled).
      FM-2.4: Information withholding (completed DONE still carrying open_tensions).
      FM-2.5: Ignored input / runtime error messages in transcript.
      FM-2.6: Reasoning-action mismatch (non-zero command exit codes in transcript).
      FM-3.1: Premature termination (status failed or error).
      FM-3.2: Incomplete verification (ci_failed=True without ci_caught=True).
      FM-3.3: Incorrect verification (completed DONE with gh_issue_updated=False).
    """
    buckets: dict[str, int] = rec["mast_failure_buckets"]
    cid = str(rec.get("conversation_id") or "")
    status = str(rec.get("status") or "").strip().lower()
    compactions = rec.get("compactions")

    if cid.startswith("unlinked:"):
        buckets.setdefault("FM-1.1", 1)
    if _is_finite_nonneg_number(compactions) and float(compactions) >= 3.0:
        buckets.setdefault("FM-1.3", 1)
    if status == "timeout" or (rec.get("has_handoff") and not rec.get("has_done") and rec.get("trigger_level") == "red"):
        buckets.setdefault("FM-1.5", 1)
    if status in {"blocked", "aborted", "cancelled", "canceled"}:
        buckets.setdefault("FM-2.3", 1)
    if rec.get("has_done") and len(rec.get("open_tensions") or []) > 0:
        buckets.setdefault("FM-2.4", 1)
    if int(rec.get("error_message_count") or 0) > 0:
        buckets.setdefault("FM-2.5", int(rec["error_message_count"]))
    if int(rec.get("transcript_exit_codes") or 0) > 0:
        buckets.setdefault("FM-2.6", int(rec["transcript_exit_codes"]))
    if status in {"failed", "error"}:
        buckets.setdefault("FM-3.1", 1)
    if rec.get("ci_failed") is True and rec.get("ci_caught") is not True:
        buckets.setdefault("FM-3.2", 1)
    if rec.get("has_done") and status in _COMPLETED_STATUSES and rec.get("gh_issue_updated") is False:
        buckets.setdefault("FM-3.3", 1)


def _backfill_from_transcripts(
    records: dict[str, dict[str, Any]],
    brain_dir: Path | None,
    warnings: list[str],
) -> tuple[int, int]:
    """Backfill missing steps/compactions/token_estimate from Antigravity transcript.jsonl."""
    effective_brain_dir = brain_dir if brain_dir is not None else _DEFAULT_BRAIN_DIR
    found_count = 0
    backfilled_count = 0
    if not effective_brain_dir.exists() or not effective_brain_dir.is_dir():
        return found_count, backfilled_count

    for cid, rec in records.items():
        if not cid or cid.startswith("unlinked:"):
            continue
        t_path = effective_brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if not t_path.is_file():
            continue
        parsed = _parse_transcript_jsonl(t_path, warnings, cid)
        if parsed is None:
            continue
        found_count += 1
        rec["has_transcript"] = True
        rec["error_message_count"] = parsed["error_message_count"]
        rec["transcript_exit_codes"] = parsed["transcript_exit_codes"]

        backfilled = False
        if rec["steps"] is None and rec["step_source"] != "explicit":
            rec["steps"] = parsed["steps"]
            rec["step_source"] = "transcript"
            backfilled = True
        if rec["compactions"] is None and rec["compaction_source"] != "explicit":
            rec["compactions"] = parsed["compactions"]
            rec["compaction_source"] = "transcript"
            backfilled = True
        if rec["tokens"] is None and rec["token_estimate"] is None:
            rec["token_estimate"] = parsed["token_estimate"]
            rec["token_estimate_source"] = parsed["token_estimate_source"]
            backfilled = True
        if not rec["model"] and parsed["model"]:
            rec["model"] = parsed["model"]
            rec["model_source"] = "transcript"
        rec["transcript_backfilled"] = backfilled
        if backfilled:
            backfilled_count += 1

    return found_count, backfilled_count


def scan_ops_dir(
    ops_dir: Path,
    *,
    brain_dir: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Scan ops_dir recursively and return (records_by_cid, discovery_stats)."""
    ops_dir = ops_dir.resolve()
    warnings: list[str] = []
    records: dict[str, dict[str, Any]] = {}

    registry_files: list[Path] = []
    done_files: list[Path] = []
    handoff_files: list[Path] = []
    pcp_dir_cards: list[Path] = []
    pcp_flat_cards: list[Path] = []

    shifts_dir = ops_dir / "shifts"
    for path in sorted(ops_dir.rglob("*.json")):
        if not path.is_file():
            continue
        name = path.name
        low = name.lower()
        if low == "done.json":
            done_files.append(path)
        elif low == "shift_handoff.json":
            handoff_files.append(path)
        elif low == "pcp_card.json":
            pcp_dir_cards.append(path)
        elif _is_registry_or_manifest_name(name):
            registry_files.append(path)
        elif path.parent == shifts_dir:
            pcp_flat_cards.append(path)

    def _get(cid: str) -> dict[str, Any]:
        if cid not in records:
            records[cid] = _new_record(cid)
        return records[cid]

    registries_parsed = 0
    registry_entries_seen = 0
    for path in registry_files:
        data = _load_json_file(path, warnings, ops_dir)
        if not isinstance(data, dict):
            continue
        convs = data.get("conversations")
        if not isinstance(convs, list):
            warnings.append(f"skipped_non_manifest: {_rel_label(path, ops_dir)} (missing conversations list)")
            continue
        registries_parsed += 1
        file_wave = _infer_wave_from_path(path, ops_dir)
        for entry_idx, entry in enumerate(convs):
            if not isinstance(entry, dict):
                continue
            cid = str(entry.get("conversation_id") or "").strip()
            if not cid:
                slot_fb = str(entry.get("slot") or "unknown").strip() or "unknown"
                cid = _unlinked_cid(path, ops_dir, file_wave, slot_fb, extra=str(entry_idx))
                warnings.append(f"missing_conversation_id: {_rel_label(path, ops_dir)} slot={slot_fb}")
            registry_entries_seen += 1
            rec = _get(cid)
            rec["has_registry"] = True
            if not rec["slot"] and isinstance(entry.get("slot"), str):
                rec["slot"] = entry["slot"].strip()
            if not rec["title"] and isinstance(entry.get("title"), str):
                rec["title"] = entry["title"].strip()

            _set_level_with_precedence(rec, entry.get("pcp_level") or entry.get("level"))
            role = _norm_role(entry.get("pcp_role") or entry.get("role"))
            if role and not rec["role"]:
                rec["role"] = role
            crole = _norm_role(entry.get("composable_role"))
            if crole and not rec["composable_role"]:
                rec["composable_role"] = crole

            eff = str(entry.get("effective_model_arg") or "").strip()
            req = str(entry.get("requested_model") or "").strip()
            mod = str(entry.get("model") or "").strip()
            if eff and rec["model_source"] != "effective_model_arg":
                rec["model"] = eff
                rec["model_source"] = "effective_model_arg"
            elif req and rec["model_source"] == "none":
                rec["model"] = req
                rec["model_source"] = "requested_model"
            elif mod and rec["model_source"] == "none":
                rec["model"] = mod
                rec["model_source"] = "model"

            launch = str(entry.get("launch_utc") or "").strip()
            if launch and _parse_iso_utc(launch) is not None:
                if not rec["launch_utc"] or _parse_iso_utc(launch) < _parse_iso_utc(rec["launch_utc"]):  # type: ignore[operator]
                    rec["launch_utc"] = launch

            parent = str(entry.get("parent_conversation_id") or data.get("parent_conversation_id") or "").strip()
            if parent and not rec["parent_conversation_id"]:
                rec["parent_conversation_id"] = parent
            if not rec["epic_issue"] and entry.get("epic_issue") is not None:
                rec["epic_issue"] = str(entry.get("epic_issue")).strip()
            if not rec["ticket_issue"] and entry.get("ticket_issue") is not None:
                rec["ticket_issue"] = str(entry.get("ticket_issue")).strip()
            _merge_unique_str_list(rec["tags"], entry.get("tags"))

            out_dir = str(entry.get("output_dir") or "").strip()
            inferred_wave = _infer_wave_from_output_dir(out_dir, ops_dir) or file_wave
            _set_wave(rec, inferred_wave, explicit=bool(inferred_wave and inferred_wave != "root"))
            _apply_optional_telemetry(rec, entry)

    # PCP cards: process per-dir pcp_card.json first, then deduplicate flat shifts/<cid>.json.
    pcp_raw_files = 0
    pcp_duplicates_removed = 0
    seen_pcp_cids: set[str] = set()
    for is_flat, path_list in ((False, pcp_dir_cards), (True, pcp_flat_cards)):
        for path in path_list:
            data = _load_json_file(path, warnings, ops_dir)
            if not isinstance(data, dict):
                continue
            cid = str(data.get("conversation_id") or "").strip()
            if not cid:
                continue
            if not (
                data.get("pcp_level")
                or data.get("level")
                or data.get("pcp_role")
                or data.get("role")
                or data.get("schema_version")
            ):
                continue
            pcp_raw_files += 1
            if cid in seen_pcp_cids:
                pcp_duplicates_removed += 1
            else:
                seen_pcp_cids.add(cid)
            rec = _get(cid)
            rec["has_pcp_card"] = True
            if not rec["slot"] and isinstance(data.get("slot"), str):
                rec["slot"] = data["slot"].strip()
            if not rec["title"] and isinstance(data.get("title"), str):
                rec["title"] = data["title"].strip()
            _set_level_with_precedence(rec, data.get("pcp_level") or data.get("level"))
            role = _norm_role(data.get("pcp_role") or data.get("role"))
            if role and not rec["role"]:
                rec["role"] = role
            crole = _norm_role(data.get("composable_role"))
            if crole and not rec["composable_role"]:
                rec["composable_role"] = crole
            eff = str(data.get("effective_model_arg") or "").strip()
            mod = str(data.get("model") or "").strip()
            if eff and rec["model_source"] != "effective_model_arg":
                rec["model"] = eff
                rec["model_source"] = "effective_model_arg"
            elif mod and rec["model_source"] == "none":
                rec["model"] = mod
                rec["model_source"] = "pcp_card"
            created = str(data.get("created_utc") or "").strip()
            if created and _parse_iso_utc(created) is not None and not rec["created_utc"]:
                rec["created_utc"] = created
            parent = str(data.get("parent_conversation_id") or "").strip()
            if parent and not rec["parent_conversation_id"]:
                rec["parent_conversation_id"] = parent
            if not rec["epic_issue"] and data.get("epic_issue") is not None:
                rec["epic_issue"] = str(data.get("epic_issue")).strip()
            if not rec["ticket_issue"] and data.get("ticket_issue") is not None:
                rec["ticket_issue"] = str(data.get("ticket_issue")).strip()
            _apply_optional_telemetry(rec, data)

            file_wave = _infer_wave_from_path(path, ops_dir)
            if not is_flat:
                _set_wave(rec, file_wave, explicit=file_wave != "root")
            elif not rec["wave"]:
                _set_wave(rec, "root", explicit=False)

    done_parsed = 0
    for path in done_files:
        data = _load_json_file(path, warnings, ops_dir)
        if not isinstance(data, dict):
            continue
        done_parsed += 1
        file_wave = _infer_wave_from_path(path, ops_dir)
        cid = str(data.get("conversation_id") or "").strip()
        if not cid:
            slot_fb = str(data.get("slot") or path.parent.name).strip() or path.parent.name
            cid = _unlinked_cid(path, ops_dir, file_wave, slot_fb)
            warnings.append(f"missing_conversation_id: {_rel_label(path, ops_dir)} slot={slot_fb}")
        rec = _get(cid)
        rec["has_done"] = True
        if not rec["slot"] and isinstance(data.get("slot"), str):
            rec["slot"] = data["slot"].strip()
        _set_level_with_precedence(rec, data.get("pcp_level") or data.get("level"))
        role = _norm_role(data.get("pcp_role") or data.get("role"))
        if role and not rec["role"]:
            rec["role"] = role
        crole = _norm_role(data.get("composable_role"))
        if crole and not rec["composable_role"]:
            rec["composable_role"] = crole
        parent = str(data.get("parent_conversation_id") or "").strip()
        if parent and not rec["parent_conversation_id"]:
            rec["parent_conversation_id"] = parent
        _set_status_with_precedence(rec, data.get("status"))
        comp = str(data.get("completed_utc") or "").strip()
        if comp and _parse_iso_utc(comp) is not None:
            rec["completed_utc"] = comp
        launch = str(data.get("launch_utc") or "").strip()
        if launch and _parse_iso_utc(launch) is not None and not rec["launch_utc"]:
            rec["launch_utc"] = launch

        eff = str(data.get("effective_model_arg") or "").strip()
        mod = str(data.get("model") or "").strip()
        if eff and rec["model_source"] != "effective_model_arg":
            rec["model"] = eff
            rec["model_source"] = "effective_model_arg"
        elif mod and rec["model_source"] == "none":
            rec["model"] = mod
            rec["model_source"] = "done_model"

        if isinstance(data.get("gh_issue_updated"), bool):
            rec["gh_issue_updated"] = data["gh_issue_updated"]
        if isinstance(data.get("pr_url"), str) and data["pr_url"].strip():
            rec["pr_url"] = data["pr_url"].strip()
        if data.get("epic") is not None and not rec["epic_issue"]:
            rec["epic_issue"] = str(data["epic"]).strip()
        _merge_unique_int_list(rec["issues"], data.get("issues"))
        if isinstance(data.get("ticket_issue"), int) and not isinstance(data.get("ticket_issue"), bool):
            _merge_unique_int_list(rec["issues"], [data["ticket_issue"]])
        _merge_unique_str_list(rec["open_tensions"], data.get("open_tensions"))
        _set_wave(rec, file_wave, explicit=file_wave != "root")
        _apply_optional_telemetry(rec, data)

    handoffs_parsed = 0
    for path in handoff_files:
        data = _load_json_file(path, warnings, ops_dir)
        if not isinstance(data, dict):
            continue
        handoffs_parsed += 1
        file_wave = _infer_wave_from_path(path, ops_dir)
        cid = str(data.get("conversation_id") or "").strip()
        if not cid:
            shift_fb = str(data.get("shift_id") or path.parent.name).strip() or path.parent.name
            cid = _unlinked_cid(path, ops_dir, file_wave, shift_fb)
            warnings.append(f"missing_conversation_id: {_rel_label(path, ops_dir)} shift={shift_fb}")
        rec = _get(cid)
        rec["has_handoff"] = True
        if not rec["slot"] and isinstance(data.get("shift_id"), str):
            rec["slot"] = data["shift_id"].strip()
        _set_level_with_precedence(rec, data.get("role_level"))
        parent = str(data.get("parent_conversation_id") or "").strip()
        if parent and not rec["parent_conversation_id"]:
            rec["parent_conversation_id"] = parent
        hoff_utc = str(data.get("handoff_utc") or "").strip()
        if hoff_utc and _parse_iso_utc(hoff_utc) is not None:
            rec["handoff_utc"] = hoff_utc
        t_lvl = str(data.get("trigger_level") or "").strip().lower()
        if t_lvl:
            rec["trigger_level"] = t_lvl
        _merge_unique_str_list(rec["trigger_reasons"], data.get("trigger_reasons"))
        _merge_unique_str_list(rec["unresolved_tensions"], data.get("unresolved_tensions"))
        _merge_unique_str_list(rec["verified_receipts"], data.get("verified_receipts"))

        _apply_optional_telemetry(rec, data)
        if rec["steps"] is None:
            parsed_steps = _extract_steps_from_reasons(rec["trigger_reasons"])
            if parsed_steps is not None:
                rec["steps"] = parsed_steps
                rec["step_source"] = "trigger_reason"

        _set_wave(rec, file_wave, explicit=file_wave != "root")

    # Inherit wave from parent chain for non-L0 records only present in flat shifts/<cid>.json (cycle-safe).
    def _resolve_inherited_wave(cid: str) -> str:
        cur = cid
        seen: set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            node = records.get(cur)
            if node is None:
                break
            if node["wave_explicit"] and node["wave"] and node["wave"] != "root":
                return node["wave"]
            cur = node.get("parent_conversation_id") or ""
        return ""

    # Separate L0 shifts cleanly into "root" unless they explicitly belong to a non-root wave dir.
    for rec in records.values():
        if not rec["wave"]:
            rec["wave"] = "root"
        if rec["level"] == "L0" and not rec["wave_explicit"]:
            rec["wave"] = "root"
        elif rec["wave"] == "root" and not rec["wave_explicit"] and rec["level"] != "L0":
            inherited = _resolve_inherited_wave(rec["conversation_id"])
            if inherited:
                rec["wave"] = inherited
                rec["wave_explicit"] = True

    # Conservatively reconcile near-miss truncated CID typos in the exact same (wave, slot).
    _dedupe_near_miss_truncated_cids(records, warnings)

    # Honesty-ladder transcript backfill (never crashes on missing brain dir or malformed lines).
    transcript_found_count, transcript_backfilled_count = _backfill_from_transcripts(records, brain_dir, warnings)

    # Deterministic MAST failure bucket derivation from observable record & transcript signals.
    for rec in records.values():
        _derive_mast_failure_buckets(rec)

    unique_convs = len(records)
    complete_telemetry_count = sum(
        1
        for rec in records.values()
        if rec.get("steps") is not None
        and rec.get("compactions") is not None
        and (rec.get("tokens") is not None or rec.get("token_estimate") is not None)
    )
    backfill_coverage_pct = round((transcript_found_count / unique_convs) * 100.0, 1) if unique_convs > 0 else 0.0
    telemetry_coverage_pct = round((complete_telemetry_count / unique_convs) * 100.0, 1) if unique_convs > 0 else 0.0

    stats: dict[str, Any] = {
        "registries_scanned": registries_parsed,
        "registry_entries_seen": registry_entries_seen,
        "pcp_cards_raw_files": pcp_raw_files,
        "pcp_cards_deduped_count": len(seen_pcp_cids),
        "pcp_duplicates_removed": pcp_duplicates_removed,
        "done_files_scanned": done_parsed,
        "handoff_files_scanned": handoffs_parsed,
        "unique_conversations": unique_convs,
        "transcript_found_count": transcript_found_count,
        "transcript_backfilled_count": transcript_backfilled_count,
        "backfill_coverage_pct": backfill_coverage_pct,
        "telemetry_coverage_pct": telemetry_coverage_pct,
        "warnings": warnings,
    }
    return records, stats


def _record_start(rec: dict[str, Any]) -> tuple[_dt.datetime | None, str]:
    dt = _parse_iso_utc(rec.get("launch_utc"))
    if dt is not None:
        return dt, "launch_utc"
    dt = _parse_iso_utc(rec.get("created_utc"))
    if dt is not None:
        return dt, "created_utc"
    return None, "none"


def _record_end(rec: dict[str, Any]) -> tuple[_dt.datetime | None, str]:
    dt = _parse_iso_utc(rec.get("completed_utc"))
    if dt is not None:
        return dt, "completed_utc"
    dt = _parse_iso_utc(rec.get("handoff_utc"))
    if dt is not None:
        return dt, "handoff_utc"
    return None, "none"


def _max_concurrency(intervals: list[tuple[_dt.datetime, _dt.datetime]]) -> int | None:
    if not intervals:
        return None
    events: list[tuple[_dt.datetime, int]] = []
    for start, end in intervals:
        events.append((start, 1))
        events.append((end, -1))
    # Process end (-1) before start (+1) at identical timestamps.
    events.sort(key=lambda item: (item[0], item[1]))
    cur = 0
    peak = 0
    for _, delta in events:
        cur += delta
        if cur > peak:
            peak = cur
    return peak


def _classify_ops_or_strategy(rec: dict[str, Any]) -> str:
    role = rec.get("composable_role") or rec.get("role") or ""
    if role in _OPS_ROLES:
        return "ops"
    if role in _STRATEGY_ROLES:
        # Refine generic builder/coordinator slots only when slot clearly denotes ops domain.
        slot_low = (rec.get("slot") or "").lower()
        if any(tok in slot_low for tok in _OPS_HINT_TOKENS):
            return "ops"
        return "strategy"
    slot_low = (rec.get("slot") or "").lower()
    if any(tok in slot_low for tok in _OPS_HINT_TOKENS):
        return "ops"
    tags_low = " ".join(rec.get("tags") or []).lower()
    if any(tok in tags_low for tok in _OPS_HINT_TOKENS):
        return "ops"
    return "unclassified"


def _compute_tree_depths(
    all_records_by_cid: dict[str, dict[str, Any]],
) -> tuple[dict[str, int], int]:
    """Compute cycle-safe tree depth per conversation_id iteratively (L0=0, L1=1, L2=2, L3=3)."""
    memo: dict[str, int] = {}
    cycle_edges: set[tuple[str, str]] = set()
    cycle_members: set[str] = set()

    for start_cid in sorted(all_records_by_cid):
        if start_cid in memo:
            continue
        path: list[str] = []
        path_index: dict[str, int] = {}
        cur = start_cid
        while cur not in memo:
            rec = all_records_by_cid.get(cur)
            if rec is None:
                break
            parent_cid = str(rec.get("parent_conversation_id") or "").strip()
            path_index[cur] = len(path)
            path.append(cur)
            if not parent_cid or parent_cid not in all_records_by_cid:
                break
            if parent_cid == cur:
                cycle_edges.add((cur, parent_cid))
                cycle_members.add(cur)
                break
            if parent_cid in path_index:
                cycle_edges.add((cur, parent_cid))
                cycle_members.update(path[path_index[parent_cid]:])
                cycle_members.add(cur)
                break
            cur = parent_cid

        for node_cid in reversed(path):
            if node_cid in memo:
                continue
            rec = all_records_by_cid[node_cid]
            base = _LEVEL_BASE_DEPTH.get(_norm_level(rec.get("level")), 0)
            parent_cid = str(rec.get("parent_conversation_id") or "").strip()
            if node_cid in cycle_members or not parent_cid or parent_cid not in memo:
                memo[node_cid] = base
            else:
                parent_depth = memo[parent_cid]
                rec_lvl = _norm_level(rec.get("level"))
                parent_lvl = _norm_level((all_records_by_cid.get(parent_cid) or {}).get("level"))
                if rec_lvl and parent_lvl and rec_lvl == parent_lvl:
                    # Lateral shift rotation (e.g. L0 shift2 -> L0 shift1) does not increase org depth.
                    memo[node_cid] = parent_depth
                else:
                    memo[node_cid] = parent_depth + 1

    return memo, len(cycle_edges)


def _tier_cost_unit(rec: dict[str, Any]) -> int:
    model = rec.get("model") or ""
    lvl = _norm_level(rec.get("level"))
    tier = _classify_model_tier(model, level=lvl) if model else "unknown"
    if tier in _TIER_COST_UNITS:
        return _TIER_COST_UNITS[tier]
    if lvl == "L0":
        return 8
    if lvl == "L1":
        return 4
    if lvl == "L2":
        return 2
    if lvl in {"L3", "WORKER"}:
        return 1
    return 1


_PLURAL_COUNTER_KEYS: frozenset[str] = frozenset({"wrong_effects", "reopens", "human_interventions"})


def _count_flag_or_int(rec: dict[str, Any], *keys: str) -> int:
    """Extract a non-negative integer count from the first present bool/int record field."""
    for key in keys:
        val = rec.get(key)
        if val is None:
            continue
        if key in _PLURAL_COUNTER_KEYS:
            parsed = _parse_nonneg_int_strict(val)
            if parsed is not None:
                return parsed
            continue
        if isinstance(val, bool):
            return 1 if val else 0
        if isinstance(val, int) and val >= 0:
            return val
        if isinstance(val, float) and math.isfinite(val) and val >= 0:
            return int(val)
    return 0


def _compute_depth_telemetry(
    recs: list[dict[str, Any]],
    *,
    all_records_by_cid: dict[str, dict[str, Any]],
    depths_by_cid: dict[str, int],
    cycles_detected: int,
    completed_done: int,
) -> dict[str, Any]:
    """Compute depth, L3 utilization, verifier separation, cost/slice, and PILOT/MAST routing telemetry."""
    l3_children_by_parent: dict[str, set[str]] = {}
    verifier_children_by_parent: dict[str, set[str]] = {}
    verifier_siblings_by_parent: dict[str, set[str]] = {}
    for cid, node in all_records_by_cid.items():
        parent_cid = str(node.get("parent_conversation_id") or "").strip()
        lvl = _norm_level(node.get("level"))
        role = _norm_role(node.get("composable_role")) or _norm_role(node.get("role"))
        node_status = str(node.get("status") or "").strip().lower()
        if parent_cid and lvl == "L3":
            l3_children_by_parent.setdefault(parent_cid, set()).add(cid)
        # P1-E4: Only passing/completed independent verifiers count toward verifier_separation_rate.
        if parent_cid and role in _VERIFIER_ROLES and node_status in _COMPLETED_STATUSES:
            verifier_children_by_parent.setdefault(parent_cid, set()).add(cid)
            verifier_siblings_by_parent.setdefault(parent_cid, set()).add(cid)

    max_tree_depth = max((depths_by_cid.get(r["conversation_id"], 0) for r in recs), default=0)
    l3_cids = {r["conversation_id"] for r in recs if _norm_level(r.get("level")) == "L3"}
    l3_convs_count = len(l3_cids)

    l2_total = 0
    l2_with_l3 = 0
    completed_l2_count = 0
    completed_l2_l3_count = 0
    verifier_separated_count = 0
    total_cost_units = 0
    l3_children_total = 0
    l3_subagents_total = 0
    accepted_goal_keys: set[str] = set()
    any_completed_declares_goal = False
    wrong_effects = 0
    reopens = 0
    human_interventions = 0
    accepted_ts_starts: list[_dt.datetime] = []
    accepted_ts_ends: list[_dt.datetime] = []

    delegation_modes: dict[str, int] = {}
    delegation_mode_recorded = 0
    tier_escalation_recorded = 0
    tier_escalated_count = 0
    role_override_recorded = 0
    role_override_count = 0
    mast_buckets: dict[str, int] = {}

    for rec in recs:
        cid = rec["conversation_id"]
        lvl = _norm_level(rec.get("level"))
        status = str(rec.get("status") or "").strip().lower()
        is_completed = bool(rec.get("has_done")) and status in _COMPLETED_STATUSES
        total_cost_units += _tier_cost_unit(rec)
        wrong_effects += _count_flag_or_int(rec, "wrong_effects", "wrong_effect")
        reopens += _count_flag_or_int(rec, "reopens", "reopened")
        human_interventions += _count_flag_or_int(rec, "human_interventions", "human_intervention")

        if is_completed:
            rec_goals = _extract_canonical_goals(rec)
            if rec_goals:
                any_completed_declares_goal = True
            if rec_goals and _is_accepted_goal_record(rec):
                accepted_goal_keys.update(rec_goals)
                start_dt, _ = _record_start(rec)
                end_dt, _ = _record_end(rec)
                if not (start_dt is not None and end_dt is not None and end_dt < start_dt):
                    if start_dt is not None:
                        accepted_ts_starts.append(start_dt)
                    if end_dt is not None:
                        accepted_ts_ends.append(end_dt)

        rec_l3_children = rec.get("l3_children_count")
        rec_l3_subagents = rec.get("l3_subagents_count")
        if isinstance(rec_l3_children, int):
            l3_children_total += rec_l3_children
        if isinstance(rec_l3_subagents, int):
            l3_subagents_total += rec_l3_subagents

        if lvl == "L2":
            l2_total += 1
            has_mode_a_child = bool(l3_children_by_parent.get(cid))
            has_reported_l3 = (isinstance(rec_l3_children, int) and rec_l3_children > 0) or (
                isinstance(rec_l3_subagents, int) and rec_l3_subagents > 0
            )
            if has_mode_a_child or has_reported_l3:
                l2_with_l3 += 1
            if is_completed:
                completed_l2_count += 1

        if lvl in {"L2", "L3"} and is_completed:
            completed_l2_l3_count += 1
            parent_cid = str(rec.get("parent_conversation_id") or "").strip()
            has_child_verifier = any(vcid != cid for vcid in verifier_children_by_parent.get(cid, set()))
            has_sibling_verifier = bool(parent_cid) and any(
                vcid != cid for vcid in verifier_siblings_by_parent.get(parent_cid, set())
            )
            if rec.get("independent_verifier_used") is True or has_child_verifier or has_sibling_verifier:
                verifier_separated_count += 1

        dm = str(rec.get("delegation_mode") or "").strip().lower()
        if dm:
            delegation_mode_recorded += 1
            delegation_modes[dm] = delegation_modes.get(dm, 0) + 1

        if isinstance(rec.get("tier_escalated"), bool):
            tier_escalation_recorded += 1
            if rec["tier_escalated"]:
                tier_escalated_count += 1
        if isinstance(rec.get("role_override_applied"), bool):
            role_override_recorded += 1
            if rec["role_override_applied"]:
                role_override_count += 1
        for bkey, bval in (rec.get("mast_failure_buckets") or {}).items():
            mast_buckets[bkey] = mast_buckets.get(bkey, 0) + int(bval)

    l3_utilization_pct = round((l2_with_l3 / l2_total) * 100.0, 1) if l2_total > 0 else 0.0
    verifier_separation_rate = (
        round((verifier_separated_count / completed_l2_l3_count) * 100.0, 1)
        if completed_l2_l3_count > 0
        else 0.0
    )
    unique_accepted_goals = len(accepted_goal_keys)
    cost_per_accepted_goal = (
        round(total_cost_units / unique_accepted_goals, 4)
        if unique_accepted_goals > 0
        else None
    )
    if unique_accepted_goals > 0:
        cost_per_verified_slice = cost_per_accepted_goal
    elif not any_completed_declares_goal and completed_done > 0:
        cost_per_verified_slice = round(total_cost_units / completed_done, 4)
    else:
        cost_per_verified_slice = None
    verified_goals_per_hour: float | None = None
    if unique_accepted_goals > 0 and accepted_ts_starts and accepted_ts_ends:
        span_seconds = (max(accepted_ts_ends) - min(accepted_ts_starts)).total_seconds()
        if span_seconds > 0:
            verified_goals_per_hour = round(unique_accepted_goals / (span_seconds / 3600.0), 4)
    tier_escalation_rate = (
        round(tier_escalated_count / tier_escalation_recorded, 4)
        if tier_escalation_recorded > 0
        else None
    )
    role_override_rate = (
        round(role_override_count / role_override_recorded, 4)
        if role_override_recorded > 0
        else None
    )

    return {
        "max_tree_depth": max_tree_depth,
        "cycles_detected": cycles_detected,
        "l3_conversations_count": l3_convs_count,
        "l2_total_count": l2_total,
        "l2_with_l3_count": l2_with_l3,
        "completed_l2_count": completed_l2_count,
        "l3_utilization_pct": l3_utilization_pct,
        "l3_children_total": l3_children_total,
        "l3_subagents_total": l3_subagents_total,
        "verifier_separated_count": verifier_separated_count,
        "completed_l2_l3_count": completed_l2_l3_count,
        "verifier_separation_rate": verifier_separation_rate,
        "total_tier_cost_units": total_cost_units,
        "unique_accepted_goals": unique_accepted_goals,
        "cost_per_accepted_goal": cost_per_accepted_goal,
        "cost_per_verified_slice": cost_per_verified_slice,
        "verified_goals_per_hour": verified_goals_per_hour,
        "wrong_effects": wrong_effects,
        "reopens": reopens,
        "human_interventions": human_interventions,
        "delegation_modes": dict(sorted(delegation_modes.items())),
        "delegation_mode_recorded_count": delegation_mode_recorded,
        "tier_escalation_rate": tier_escalation_rate,
        "tier_escalated_count": tier_escalated_count,
        "tier_escalation_recorded_count": tier_escalation_recorded,
        "role_override_rate": role_override_rate,
        "role_override_count": role_override_count,
        "role_override_recorded_count": role_override_recorded,
        "mast_failure_buckets": dict(sorted(mast_buckets.items())),
    }


def _compute_group_metrics(
    recs: list[dict[str, Any]],
    *,
    scope: str,
    all_records_by_cid: dict[str, dict[str, Any]] | None = None,
    depths_by_cid: dict[str, int] | None = None,
    cycles_detected: int = 0,
) -> dict[str, Any]:
    total = len(recs)
    starts: list[_dt.datetime] = []
    ends: list[_dt.datetime] = []
    paired_durations: list[float] = []
    intervals: list[tuple[_dt.datetime, _dt.datetime]] = []

    by_level: dict[str, int] = {}
    by_status: dict[str, int] = {}
    by_model_counts: dict[str, int] = {}
    by_tier_counts: dict[str, int] = {}
    model_recorded = 0

    handoffs_count = 0
    trigger_levels: dict[str, int] = {}
    compaction_vals: list[float] = []

    ci_reported = 0
    ci_failed_count = 0
    ci_caught_count = 0
    ci_text_mentions = 0
    windows_ci_mentions = 0
    packaging_mentions = 0

    l0_l1_total = 0
    l0_l1_steps_vals: list[float] = []
    step_sources: dict[str, int] = {}
    all_steps_reported = 0

    completed_done = 0
    completed_issue_ids: set[int] = set()
    ops_steps_vals: list[float] = []
    strategy_steps_vals: list[float] = []
    ops_convs = 0
    strategy_convs = 0
    unclassified_convs = 0

    for rec in recs:
        lvl = rec.get("level") or "UNKNOWN"
        by_level[lvl] = by_level.get(lvl, 0) + 1

        if rec.get("has_done") and rec.get("status"):
            st = rec["status"]
        elif rec.get("has_handoff"):
            st = "handed_off"
        else:
            st = "in_progress"
        by_status[st] = by_status.get(st, 0) + 1

        if rec.get("has_done") and str(rec.get("status") or "").strip().lower() in _COMPLETED_STATUSES:
            completed_done += 1
            for num in rec.get("issues") or []:
                completed_issue_ids.add(num)

        start_dt, _ = _record_start(rec)
        end_dt, _ = _record_end(rec)
        # P1-E9: Guard reversed timestamps (end_dt < start_dt) by excluding the invalid interval.
        if not (start_dt is not None and end_dt is not None and end_dt < start_dt):
            if start_dt is not None:
                starts.append(start_dt)
            if end_dt is not None:
                ends.append(end_dt)
            if start_dt is not None and end_dt is not None:
                paired_durations.append((end_dt - start_dt).total_seconds())
                intervals.append((start_dt, end_dt))

        model = rec.get("model") or ""
        if model:
            model_recorded += 1
            model_key = model
            tier_key = _classify_model_tier(model, level=lvl)
        else:
            model_key = "unrecorded"
            tier_key = "unknown"
        by_model_counts[model_key] = by_model_counts.get(model_key, 0) + 1
        by_tier_counts[tier_key] = by_tier_counts.get(tier_key, 0) + 1

        if rec.get("has_handoff"):
            handoffs_count += 1
            tl = rec.get("trigger_level") or "unspecified"
            trigger_levels[tl] = trigger_levels.get(tl, 0) + 1

        if _is_finite_nonneg_number(rec.get("compactions")):
            compaction_vals.append(float(rec["compactions"]))

        has_ci_bool = any(isinstance(rec.get(k), bool) for k in ("ci_caught", "ci_failed", "ci_passed"))
        if has_ci_bool:
            ci_reported += 1
            # P1-E5: Count failures and caught failures accurately; ci_failed=True & ci_caught=False yields 0.0, not 1.0.
            if rec.get("ci_failed") is True:
                ci_failed_count += 1
                if rec.get("ci_caught") is True:
                    ci_caught_count += 1

        text_blob = "\n".join(
            (rec.get("open_tensions") or [])
            + (rec.get("unresolved_tensions") or [])
            + (rec.get("verified_receipts") or [])
        )
        if text_blob:
            if _CI_FAIL_TEXT_RE.search(text_blob):
                ci_text_mentions += 1
            if _WINDOWS_CI_TEXT_RE.search(text_blob):
                windows_ci_mentions += 1
            if _PACKAGING_TEXT_RE.search(text_blob):
                packaging_mentions += 1

        if _is_finite_nonneg_number(rec.get("steps")):
            all_steps_reported += 1
            src = rec.get("step_source") or "explicit"
            step_sources[src] = step_sources.get(src, 0) + 1

        if lvl in {"L0", "L1"}:
            l0_l1_total += 1
            if _is_finite_nonneg_number(rec.get("steps")):
                l0_l1_steps_vals.append(float(rec["steps"]))

        if _is_finite_nonneg_number(rec.get("ops_steps")):
            ops_steps_vals.append(float(rec["ops_steps"]))
        if _is_finite_nonneg_number(rec.get("strategy_steps")):
            strategy_steps_vals.append(float(rec["strategy_steps"]))

        cls = _classify_ops_or_strategy(rec)
        if cls == "ops":
            ops_convs += 1
        elif cls == "strategy":
            strategy_convs += 1
        else:
            unclassified_convs += 1

    wall_clock_seconds: float | None = None
    window_start_utc: str | None = None
    window_end_utc: str | None = None
    if starts and ends:
        min_start = min(starts)
        max_end = max(ends)
        if max_end >= min_start:
            wall_clock_seconds = round((max_end - min_start).total_seconds(), 2)
            window_start_utc = min_start.strftime("%Y-%m-%dT%H:%M:%SZ")
            window_end_utc = max_end.strftime("%Y-%m-%dT%H:%M:%SZ")

    sum_child_seconds = round(sum(paired_durations), 2) if paired_durations else None
    parallelism_factor: float | None = None
    if wall_clock_seconds is not None and wall_clock_seconds > 0 and sum_child_seconds is not None:
        parallelism_factor = round(sum_child_seconds / wall_clock_seconds, 2)

    def _pct_map(counts: dict[str, int], denom: int) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for k in sorted(counts):
            c = counts[k]
            out[k] = {
                "count": c,
                "pct": round((c / denom) * 100.0, 1) if denom > 0 else 0.0,
            }
        return out

    l0_l1_steps_total: int | float | None = None
    if l0_l1_steps_vals:
        raw_sum = sum(l0_l1_steps_vals)
        l0_l1_steps_total = int(raw_sum) if float(raw_sum).is_integer() else round(raw_sum, 2)
    l0_l1_step_efficiency: float | None = None
    if l0_l1_steps_total is not None and l0_l1_steps_total > 0:
        l0_l1_step_efficiency = round(completed_done / l0_l1_steps_total, 4)

    proxy_ratio: float | None = round(ops_convs / strategy_convs, 4) if strategy_convs > 0 else None
    explicit_ops_strat = bool(ops_steps_vals and strategy_steps_vals)
    explicit_step_ratio: float | None = None
    if explicit_ops_strat:
        strat_sum = sum(strategy_steps_vals)
        ops_sum = sum(ops_steps_vals)
        explicit_step_ratio = round(ops_sum / strat_sum, 4) if strat_sum > 0 else None
        ops_to_strategy_ratio: dict[str, Any] = {
            "value": explicit_step_ratio,
            "method": "explicit_steps",
            "proxy_ratio": proxy_ratio,
            "explicit_step_ratio": explicit_step_ratio,
            "ops_value": ops_sum,
            "strategy_value": strat_sum,
            "ops_conversations": ops_convs,
            "strategy_conversations": strategy_convs,
            "unclassified_conversations": unclassified_convs,
            "recorded_count": min(len(ops_steps_vals), len(strategy_steps_vals)),
            "total_count": total,
        }
    else:
        ops_to_strategy_ratio = {
            "value": proxy_ratio,
            "method": "conversation_proxy",
            "proxy_ratio": proxy_ratio,
            "explicit_step_ratio": None,
            "ops_conversations": ops_convs,
            "strategy_conversations": strategy_convs,
            "unclassified_conversations": unclassified_convs,
            "explicit_steps_recorded_count": 0,
            "total_count": total,
        }

    if all_records_by_cid is None:
        all_records_by_cid = {r["conversation_id"]: r for r in recs}
    if depths_by_cid is None:
        depths_by_cid, cycles_detected = _compute_tree_depths(all_records_by_cid)
    depth_telemetry = _compute_depth_telemetry(
        recs,
        all_records_by_cid=all_records_by_cid,
        depths_by_cid=depths_by_cid,
        cycles_detected=cycles_detected,
        completed_done=completed_done,
    )

    return {
        "scope": scope,
        "conversations_total": total,
        "by_level": dict(sorted(by_level.items())),
        "by_status": dict(sorted(by_status.items())),
        "completed_done_count": completed_done,
        "completed_issue_ids_count": len(completed_issue_ids),
        "unique_accepted_goals": depth_telemetry["unique_accepted_goals"],
        "cost_per_accepted_goal": depth_telemetry["cost_per_accepted_goal"],
        "verified_goals_per_hour": depth_telemetry["verified_goals_per_hour"],
        "wrong_effects": depth_telemetry["wrong_effects"],
        "reopens": depth_telemetry["reopens"],
        "human_interventions": depth_telemetry["human_interventions"],
        "window_start_utc": window_start_utc,
        "window_end_utc": window_end_utc,
        "wall_clock_seconds": wall_clock_seconds,
        "sum_child_duration_seconds": sum_child_seconds,
        "paired_duration_coverage": {"recorded": len(paired_durations), "total": total},
        "parallelism_factor": parallelism_factor,
        "max_concurrent_shifts": _max_concurrency(intervals),
        "depth_telemetry": depth_telemetry,
        "model_tier_mix": {
            "coverage": {"recorded": model_recorded, "total": total},
            "by_model": _pct_map(by_model_counts, total),
            "by_tier": _pct_map(by_tier_counts, total),
        },
        "rotation": {
            "shift_handoffs_count": handoffs_count,
            "rotation_rate": round(handoffs_count / total, 4) if total > 0 else None,
            "trigger_levels": dict(sorted(trigger_levels.items())),
        },
        "compactions": {
            "avg_per_shift": round(sum(compaction_vals) / len(compaction_vals), 2) if compaction_vals else None,
            "total": sum(compaction_vals) if compaction_vals else None,
            "recorded_count": len(compaction_vals),
            "total_count": total,
        },
        "ci_catch_rate": {
            "value": (
                round(ci_caught_count / ci_failed_count, 4)
                if ci_failed_count > 0
                else (0.0 if ci_reported > 0 else None)
            ),
            "caught_count": ci_caught_count,
            "failed_count": ci_failed_count,
            "reported_count": ci_reported,
            "total_count": total,
            "source": "explicit" if ci_reported > 0 else "none",
            "text_failure_mentions": ci_text_mentions,
        },
        "l0_l1_step_efficiency": {
            "value": l0_l1_step_efficiency,
            "completed_done_count": completed_done,
            "l0_l1_steps_total": l0_l1_steps_total,
            "l0_l1_steps_recorded_count": len(l0_l1_steps_vals),
            "l0_l1_total_count": l0_l1_total,
            "all_steps_recorded_count": all_steps_reported,
            "step_sources": dict(sorted(step_sources.items())),
        },
        "ops_to_strategy_ratio": ops_to_strategy_ratio,
        "_text_signals": {
            "windows_ci_mentions": windows_ci_mentions,
            "packaging_mentions": packaging_mentions,
        },
    }


def _is_l3_epoch_wave(wave_name: str, wave_records: list[dict[str, Any]]) -> bool:
    """Return True only for L3-epoch waves (wave >= 6 or explicit L3 schema present)."""
    m = _WAVE_NUM_RE.search(wave_name)
    if m and int(m.group(1)) >= 6:
        return True
    for r in wave_records:
        if _norm_level(r.get("level")) == "L3":
            return True
        if r.get("l3_children_count") is not None or r.get("l3_subagents_count") is not None:
            return True
    return False


def _build_recommendations(
    waves: dict[str, dict[str, Any]],
    root: dict[str, Any],
    overall: dict[str, Any],
    records: list[dict[str, Any]],
) -> list[dict[str, str]]:
    recs: list[dict[str, str]] = []
    records_by_wave: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        w = str(r.get("wave") or "root")
        records_by_wave.setdefault(w, []).append(r)

    comp = overall["compactions"]
    if comp["recorded_count"] == 0 and comp["total_count"] > 0:
        recs.append({
            "priority": "P1",
            "category": "telemetry_gap",
            "finding": f"Compaction count is not recorded on 0/{comp['total_count']} conversations.",
            "action": "Emit numeric `compactions` in DONE.json and SHIFT_HANDOFF.json so rotation thresholds can be tuned empirically.",
        })

    ci = overall["ci_catch_rate"]
    if ci["reported_count"] == 0 and ci["total_count"] > 0:
        extra = ""
        if ci["text_failure_mentions"] > 0:
            extra = f" ({ci['text_failure_mentions']} record(s) mention CI failures in prose)"
        recs.append({
            "priority": "P1",
            "category": "telemetry_gap",
            "finding": f"Structured CI catch booleans are not recorded on 0/{ci['total_count']} conversations{extra}.",
            "action": "Add explicit `ci_caught`/`ci_failed` booleans to DONE.json when PR/CI checks complete.",
        })

    o2s = overall["ops_to_strategy_ratio"]
    if o2s["method"] == "conversation_proxy":
        recs.append({
            "priority": "P1",
            "category": "telemetry_gap",
            "finding": f"ops_to_strategy_ratio uses conversation_proxy because explicit ops_steps/strategy_steps are missing (0/{o2s['total_count']}).",
            "action": "Record `steps`, `ops_steps`, and `strategy_steps` per shift to separate coordinator strategy cost from bookkeeping.",
        })

    # Yellow/red step-budget rotations.
    for r in records:
        if r.get("has_handoff") and r.get("trigger_level") in {"yellow", "red"}:
            step_txt = f"steps={r['steps']} ({r['step_source']})" if _is_number(r.get("steps")) else "steps=N/A"
            recs.append({
                "priority": "P0" if r["trigger_level"] == "red" else "P1",
                "category": "shift_rotation",
                "finding": f"{r['slot'] or r['conversation_id'][:8]} triggered {r['trigger_level'].upper()} rotation ({step_txt}).",
                "action": "Offload mechanical ops (board seeding, wave closeout, hygiene checks) to single-shot CLIs and cheap worker roles (`chief_of_staff`).",
            })

    # Wave-specific checks.
    for wave_name, wm in sorted(waves.items()):
        pf = wm["parallelism_factor"]
        if wm["completed_done_count"] >= 2 and pf is not None and pf < 1.5:
            recs.append({
                "priority": "P1",
                "category": "parallelism",
                "finding": f"{wave_name} parallelism_factor is {pf:.2f}x (<1.50x target) across {wm['conversations_total']} conversations.",
                "action": "Partition `owned_globs` disjointly pre-flight and launch independent L2 slots in parallel.",
            })
        elif wm["completed_done_count"] == 0 and wm["conversations_total"] > 0:
            recs.append({
                "priority": "P2",
                "category": "in_progress",
                "finding": f"{wave_name} has {wm['conversations_total']} active conversation(s) with 0 completed DONE.json files yet.",
                "action": "Re-run rsi_metrics.py after wave closeout to compare wall-clock and parallelism deltas.",
            })
        dt = wm.get("depth_telemetry") or {}
        if (
            _is_l3_epoch_wave(wave_name, records_by_wave.get(wave_name, []))
            and int(dt.get("completed_l2_count") or 0) >= 3
            and float(dt.get("l3_utilization_pct") or 0.0) == 0.0
        ):
            recs.append({
                "priority": "P1",
                "category": "l3_underutilization",
                "finding": (
                    f"{wave_name} completed {dt['completed_l2_count']} L2 shift(s) with 0.0% L3 utilization "
                    f"(max_tree_depth={dt.get('max_tree_depth', 0)})."
                ),
                "action": (
                    "Decompose multi-file or multi-concern L2 work via Mode A top-level L3 conversations "
                    "(`org_bus.py launch-one --level L3`) or Mode B atomic scoped subagents (`swarm`/`invoke_subagent`)."
                ),
            })

    # Cheap-role routing opportunity (check non-L0 Neon Medium share vs ops/worker tasks).
    ops_on_l1 = [
        r for r in records
        if r.get("level") == "L1" and _classify_model_tier(r.get("model") or "") == "l1"
        and _classify_ops_or_strategy(r) == "ops"
    ]
    if ops_on_l1:
        slots = ", ".join(sorted({r["slot"] or r["conversation_id"][:8] for r in ops_on_l1})[:4])
        recs.append({
            "priority": "P1",
            "category": "cost_routing",
            "finding": f"{len(ops_on_l1)} ops-heavy L1 shift(s) ran on L1 Neon Medium ({slots}).",
            "action": "Route ops/bookkeeping coordinators (`chief_of_staff`, `hygiene`, `verifier`) to the `worker` tier via role-aware routing.",
        })

    # Text signals for recurring friction themes.
    sig = overall.get("_text_signals") or {}
    if sig.get("windows_ci_mentions", 0) > 0:
        recs.append({
            "priority": "P0",
            "category": "cross_os_ci",
            "finding": f"{sig['windows_ci_mentions']} record(s) mention Windows CI/BOM/symlink friction.",
            "action": "Keep UTF-8-sig decoding and NTFS junction/symlink tests enforced in cross-OS CI before tagging releases.",
        })
    if sig.get("packaging_mentions", 0) > 0:
        recs.append({
            "priority": "P2",
            "category": "packaging",
            "finding": f"{sig['packaging_mentions']} record(s) note wheel/sdist/pyproject.toml packaging warnings.",
            "action": "Bundle plugin data files in pyproject.toml/MANIFEST.in and promote release.yml warnings to hard assertions.",
        })

    # Cap to top 8, sorted by priority.
    prio_rank = {"P0": 0, "P1": 1, "P2": 2}
    recs.sort(key=lambda item: (prio_rank.get(item["priority"], 9), item["category"]))
    if not recs:
        recs.append({
            "priority": "P2",
            "category": "healthy",
            "finding": "All tracked telemetry fields are populated and no bottleneck threshold tripped.",
            "action": "Continue monitoring wave-over-wave deltas after the next RSI cycle.",
        })
    return recs[:8]


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    pos = (len(sorted_vals) - 1) * pct
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(sorted_vals[lo], 2)
    frac = pos - lo
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac, 2)


def _dominant_tier(tiers_observed: dict[str, int]) -> str:
    known = [(tier, count) for tier, count in tiers_observed.items() if tier in _TIER_COST_RANK and count > 0]
    if not known:
        return ""
    known.sort(key=lambda item: (-item[1], _TIER_COST_RANK[item[0]]))
    return known[0][0]


def _evaluate_role_tier(
    role_key: str,
    *,
    sample_size: int,
    terminal_count: int,
    success_rate: float | None,
    compactions_mean: float | None,
    handoff_count: int,
    steps_mean: float | None,
    cost_mean: float | None,
    tiers_observed: dict[str, int],
    min_samples: int,
    recorded_steps: int = 0,
    recorded_cost_or_tokens: int = 0,
) -> tuple[str | None, str]:
    if sample_size < min_samples:
        return None, f"insufficient samples ({sample_size}/{min_samples})"
    if terminal_count == 0 or success_rate is None:
        return None, f"no terminal outcomes recorded (0/{sample_size})"

    can_downgrade = (
        recorded_steps >= _SCORECARD_DOWNGRADE_MIN_TELEMETRY
        and recorded_cost_or_tokens >= _SCORECARD_DOWNGRADE_MIN_TELEMETRY
    )
    downgrade_gate_reason = (
        f"downgrade gated: recorded_steps={recorded_steps}/{_SCORECARD_DOWNGRADE_MIN_TELEMETRY}, "
        f"recorded_cost_or_tokens={recorded_cost_or_tokens}/{_SCORECARD_DOWNGRADE_MIN_TELEMETRY}"
    )

    dom_tier = _dominant_tier(tiers_observed)
    handoff_rate = handoff_count / sample_size if sample_size > 0 else 0.0
    high_friction = (
        (compactions_mean is not None and compactions_mean >= _SCORECARD_HIGH_COMPACTION_RATE)
        or handoff_rate >= _SCORECARD_HIGH_HANDOFF_RATE
    )
    comp_txt = f"{compactions_mean:.2f}" if compactions_mean is not None else "N/A"
    light_profile = (
        role_key in _LIGHTWEIGHT_ROLES
        or (
            steps_mean is not None
            and steps_mean <= _SCORECARD_LIGHT_STEPS_MAX
            and (cost_mean is None or cost_mean <= _SCORECARD_LIGHT_COST_MAX)
        )
    )

    if dom_tier in {"", "worker", "l3", "l3_subagent"}:
        label = dom_tier or "unspecified"
        if success_rate < _SCORECARD_LOW_SUCCESS:
            return (
                "l2",
                f"escalate {label}->l2: success_rate={success_rate:.2f} (<{_SCORECARD_LOW_SUCCESS:.2f}) across {terminal_count}/{sample_size} terminal runs",
            )
        if high_friction:
            return (
                "l2",
                f"escalate {label}->l2: high friction (compactions_mean={comp_txt}, handoff_rate={handoff_rate:.2f})",
            )
        if success_rate >= _SCORECARD_HIGH_SUCCESS:
            return (
                "worker",
                f"success_rate={success_rate:.2f} across {terminal_count}/{sample_size} terminal runs on worker tier",
            )
        return (
            "worker",
            f"moderate success_rate={success_rate:.2f} across {terminal_count}/{sample_size} terminal runs; retain worker tier",
        )

    if dom_tier == "l2":
        if success_rate < _SCORECARD_LOW_SUCCESS:
            return (
                "l1",
                f"escalate l2->l1: success_rate={success_rate:.2f} (<{_SCORECARD_LOW_SUCCESS:.2f}) across {terminal_count}/{sample_size} terminal runs",
            )
        if high_friction and role_key not in _LIGHTWEIGHT_ROLES:
            return (
                "l1",
                f"escalate l2->l1: high friction (compactions_mean={comp_txt}, handoff_rate={handoff_rate:.2f})",
            )
        if success_rate >= _SCORECARD_HIGH_SUCCESS and light_profile:
            if not can_downgrade:
                return "l2", f"retain l2 ({downgrade_gate_reason})"
            return (
                "worker",
                f"downgrade l2->worker: success_rate={success_rate:.2f} across {terminal_count}/{sample_size} terminal runs with lightweight profile",
            )
        return (
            "l2",
            f"success_rate={success_rate:.2f} across {terminal_count}/{sample_size} terminal runs on l2 tier",
        )

    if dom_tier == "l1":
        if success_rate >= _SCORECARD_HIGH_SUCCESS and role_key in _LIGHTWEIGHT_ROLES:
            if not can_downgrade:
                return "l1", f"retain l1 ({downgrade_gate_reason})"
            return (
                "worker",
                f"downgrade l1->worker: success_rate={success_rate:.2f} on lightweight role",
            )
        if success_rate >= _SCORECARD_HIGH_SUCCESS and role_key != "coordinator":
            if not can_downgrade:
                return "l1", f"retain l1 ({downgrade_gate_reason})"
            if steps_mean is not None and steps_mean <= _SCORECARD_LIGHT_STEPS_MAX and (
                cost_mean is None or cost_mean <= _SCORECARD_LIGHT_COST_MAX
            ):
                return (
                    "worker",
                    f"downgrade l1->worker: success_rate={success_rate:.2f} with low steps/cost",
                )
            return (
                "l2",
                f"downgrade l1->l2: success_rate={success_rate:.2f} across {terminal_count}/{sample_size} terminal runs",
            )
        return (
            "l1",
            f"success_rate={success_rate:.2f} across {terminal_count}/{sample_size} terminal runs on l1 tier",
        )

    if dom_tier == "l0":
        return None, "observed on L0 tier only; excluded from child role_overrides"

    return None, f"unmapped dominant tier {dom_tier!r}"


def build_role_scorecards(
    records: list[dict[str, Any]],
    *,
    min_samples: int = _DEFAULT_MIN_SAMPLES,
) -> dict[str, dict[str, Any]]:
    """Aggregate empirical per-role scorecards with strict null-vs-0 semantics."""
    if min_samples < 1:
        raise ValueError(f"min_samples must be >= 1, got {min_samples!r}")

    grouped: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        role_key = _norm_role(rec.get("composable_role")) or _norm_role(rec.get("role")) or "unspecified"
        grouped.setdefault(role_key, []).append(rec)

    scorecards: dict[str, dict[str, Any]] = {}
    for role_key in sorted(grouped):
        recs = grouped[role_key]
        sample_size = len(recs)
        completed_count = 0
        failed_or_blocked_count = 0
        handoff_count = 0
        durations: list[float] = []
        steps_vals: list[float] = []
        comp_vals: list[float] = []
        cost_vals: list[float] = []
        token_vals: list[float] = []
        recorded_cost_or_tokens = 0
        models_observed: dict[str, int] = {}
        tiers_observed: dict[str, int] = {}

        for rec in recs:
            status = str(rec.get("status") or "").strip().lower()
            has_handoff = bool(rec.get("has_handoff")) or status == "handed_off"
            if has_handoff:
                handoff_count += 1
            if status in _COMPLETED_STATUSES:
                completed_count += 1
            elif status in _FAILED_OR_BLOCKED_STATUSES:
                failed_or_blocked_count += 1

            start_dt, _ = _record_start(rec)
            end_dt, _ = _record_end(rec)
            if start_dt is not None and end_dt is not None and end_dt >= start_dt:
                durations.append((end_dt - start_dt).total_seconds())
            elif _is_finite_nonneg_number(rec.get("duration_seconds")):
                durations.append(float(rec["duration_seconds"]))

            if _is_finite_nonneg_number(rec.get("steps")):
                steps_vals.append(float(rec["steps"]))
            if _is_finite_nonneg_number(rec.get("compactions")):
                comp_vals.append(float(rec["compactions"]))
            has_cost = _is_finite_nonneg_number(rec.get("cost_usd"))
            has_tokens = _is_finite_nonneg_number(rec.get("tokens"))
            if has_cost:
                cost_vals.append(float(rec["cost_usd"]))
            if has_tokens:
                token_vals.append(float(rec["tokens"]))
            if has_cost or has_tokens:
                recorded_cost_or_tokens += 1

            model = str(rec.get("model") or "").strip()
            if model:
                models_observed[model] = models_observed.get(model, 0) + 1
                tier = _classify_model_tier(model, level=str(rec.get("level") or ""))
                tiers_observed[tier] = tiers_observed.get(tier, 0) + 1

        terminal_count = completed_count + failed_or_blocked_count
        success_rate = round(completed_count / terminal_count, 4) if terminal_count > 0 else None

        durations_sorted = sorted(durations)
        dur_block = {
            "recorded": len(durations_sorted),
            "mean": round(statistics.fmean(durations_sorted), 2) if durations_sorted else None,
            "median": round(statistics.median(durations_sorted), 2) if durations_sorted else None,
            "p90": _percentile(durations_sorted, 0.90),
        }

        if steps_vals:
            s_raw = sum(steps_vals)
            steps_total: int | float | None = int(s_raw) if float(s_raw).is_integer() else round(s_raw, 2)
            steps_mean: float | None = round(statistics.fmean(steps_vals), 2)
        else:
            steps_total = None
            steps_mean = None

        comp_mean = round(statistics.fmean(comp_vals), 2) if comp_vals else None

        if cost_vals:
            cost_total: float | None = round(sum(cost_vals), 6)
            cost_mean: float | None = round(statistics.fmean(cost_vals), 6)
        else:
            cost_total = None
            cost_mean = None

        if token_vals:
            t_raw = sum(token_vals)
            tokens_total: int | float | None = int(t_raw) if float(t_raw).is_integer() else round(t_raw, 2)
            tokens_mean: float | None = round(statistics.fmean(token_vals), 2)
        else:
            tokens_total = None
            tokens_mean = None

        if sample_size == 0:
            confidence = "none"
        elif sample_size < min_samples:
            confidence = "low"
        elif sample_size < 10:
            confidence = "medium"
        else:
            confidence = "high"

        rec_tier, rec_reason = _evaluate_role_tier(
            role_key,
            sample_size=sample_size,
            terminal_count=terminal_count,
            success_rate=success_rate,
            compactions_mean=comp_mean,
            handoff_count=handoff_count,
            steps_mean=steps_mean,
            cost_mean=cost_mean,
            tiers_observed=tiers_observed,
            min_samples=min_samples,
            recorded_steps=len(steps_vals),
            recorded_cost_or_tokens=recorded_cost_or_tokens,
        )

        scorecards[role_key] = {
            "role": role_key,
            "sample_size": sample_size,
            "terminal_count": terminal_count,
            "completed_count": completed_count,
            "failed_or_blocked_count": failed_or_blocked_count,
            "handoff_count": handoff_count,
            "recorded_steps": len(steps_vals),
            "recorded_cost_or_tokens": recorded_cost_or_tokens,
            "success_rate": success_rate,
            "duration_seconds": dur_block,
            "steps": {"recorded": len(steps_vals), "mean": steps_mean, "total": steps_total},
            "compactions": {"recorded": len(comp_vals), "mean": comp_mean},
            "cost_usd": {"recorded": len(cost_vals), "total": cost_total, "mean": cost_mean},
            "tokens": {"recorded": len(token_vals), "total": tokens_total, "mean": tokens_mean},
            "models_observed": dict(sorted(models_observed.items())),
            "tiers_observed": dict(sorted(tiers_observed.items())),
            "confidence": confidence,
            "recommended_tier": rec_tier,
            "recommended_reason": rec_reason,
        }

    return scorecards


def recommend_role_overrides(
    scorecards: dict[str, dict[str, Any]],
    *,
    min_samples: int = _DEFAULT_MIN_SAMPLES,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Derive banned-model-safe `models.role_overrides` recommendations from scorecards."""
    if min_samples < 1:
        raise ValueError(f"min_samples must be >= 1, got {min_samples!r}")

    config_loader = _load_config_loader()
    default_cfg: dict[str, Any] | None = None
    if config_loader is not None:
        default_cfg = config_loader.load_config(Path.cwd())
    loaded_cfg = cfg if cfg is not None else default_cfg

    def _resolve_candidate(cand: str) -> str:
        low = cand.strip().lower()
        if config_loader is None:
            return cand.strip()
        if low in {"l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper"}:
            return config_loader.resolve_model(low, cfg=loaded_cfg)
        return config_loader.resolve_model_alias(cand.strip(), loaded_cfg)

    def _is_banned_candidate(cand: str, resolved: str) -> bool:
        if cand.strip().lower() == "l0":
            return True
        if config_loader is None:
            return False
        for target in (cand, resolved):
            banned, _ = config_loader.is_model_banned(target, allow_l0=False, cfg=loaded_cfg)
            if banned:
                return True
            if cfg is not None and not isinstance(cfg.get("banned_models"), dict) and default_cfg is not None:
                banned_def, _ = config_loader.is_model_banned(target, allow_l0=False, cfg=default_cfg)
                if banned_def:
                    return True
        return False

    role_overrides: dict[str, str] = {}
    skipped_low_confidence: list[str] = []

    for role_key in sorted(scorecards):
        card = scorecards[role_key]
        if not isinstance(card, dict):
            skipped_low_confidence.append(role_key)
            continue
        sample_size = int(card.get("sample_size") or 0)
        if sample_size < min_samples:
            skipped_low_confidence.append(role_key)
            continue

        cand = str(card.get("recommended_tier") or "").strip()
        if not cand:
            terminal_count = int(card.get("terminal_count") or 0)
            sr = card.get("success_rate")
            comp_mean = (card.get("compactions") or {}).get("mean") if isinstance(card.get("compactions"), dict) else None
            steps_block = card.get("steps") if isinstance(card.get("steps"), dict) else {}
            cost_block = card.get("cost_usd") if isinstance(card.get("cost_usd"), dict) else {}
            tok_block = card.get("tokens") if isinstance(card.get("tokens"), dict) else {}
            steps_mean = steps_block.get("mean")
            cost_mean = cost_block.get("mean")
            rec_steps = int(card.get("recorded_steps") if _is_finite_nonneg_number(card.get("recorded_steps")) else (steps_block.get("recorded") or 0))
            rec_cost_or_tok = int(
                card.get("recorded_cost_or_tokens")
                if _is_finite_nonneg_number(card.get("recorded_cost_or_tokens"))
                else max(int(cost_block.get("recorded") or 0), int(tok_block.get("recorded") or 0))
            )
            tiers_obs = card.get("tiers_observed") if isinstance(card.get("tiers_observed"), dict) else {}
            evaluated, _ = _evaluate_role_tier(
                role_key,
                sample_size=sample_size,
                terminal_count=terminal_count,
                success_rate=float(sr) if _is_finite_nonneg_number(sr) else None,
                compactions_mean=float(comp_mean) if _is_finite_nonneg_number(comp_mean) else None,
                handoff_count=int(card.get("handoff_count") or 0),
                steps_mean=float(steps_mean) if _is_finite_nonneg_number(steps_mean) else None,
                cost_mean=float(cost_mean) if _is_finite_nonneg_number(cost_mean) else None,
                tiers_observed=tiers_obs,
                min_samples=min_samples,
                recorded_steps=rec_steps,
                recorded_cost_or_tokens=rec_cost_or_tok,
            )
            cand = evaluated or ""
        if not cand:
            continue

        resolved = _resolve_candidate(cand)
        if _is_banned_candidate(cand, resolved):
            continue
        role_overrides[role_key] = cand

    return {
        "min_samples": min_samples,
        "role_overrides": role_overrides,
        "skipped_low_confidence": skipped_low_confidence,
    }


def _natural_wave_key(name: str) -> tuple[tuple[int, int | str], ...]:
    """Sort wave names naturally so wave2 precedes wave10."""
    parts = re.split(r"(\d+)", str(name).lower())
    return tuple((0, int(tok)) if tok.isdigit() else (1, tok) for tok in parts if tok)


def levenshtein_distance(a: str, b: str, *, max_dist: int | None = None) -> int:
    """Compute Levenshtein edit distance with optional early-exit cutoff."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if max_dist is not None and abs(la - lb) > max_dist:
        return max_dist + 1
    if la == 0:
        return lb
    if lb == 0:
        return la
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    prev = list(range(la + 1))
    for j in range(1, lb + 1):
        bj = b[j - 1]
        cur = [j] + [0] * la
        row_min = cur[0]
        for i in range(1, la + 1):
            cost = 0 if a[i - 1] == bj else 1
            val = min(prev[i] + 1, cur[i - 1] + 1, prev[i - 1] + cost)
            cur[i] = val
            if val < row_min:
                row_min = val
        if max_dist is not None and row_min > max_dist:
            return max_dist + 1
        prev = cur
    return prev[la]


def detect_parent_cid_anomalies(
    records_map: dict[str, dict[str, Any]],
    *,
    max_typo_distance: int = 3,
) -> list[dict[str, Any]]:
    """Detect missing or near-miss typo parent_conversation_id references.

    Excludes root L0 cards (whose parent may be null/empty or an external root label).
    """
    real_cids = sorted(cid for cid in records_map if not cid.startswith("unlinked:"))
    known_cids = set(records_map.keys())
    anomalies: list[dict[str, Any]] = []

    for cid in sorted(records_map):
        rec = records_map[cid]
        parent = str(rec.get("parent_conversation_id") or "").strip()
        if not parent or parent in known_cids:
            continue
        if _norm_level(rec.get("level")) == "L0":
            continue

        best_cid: str | None = None
        best_dist: int | None = None
        for cand in real_cids:
            if cand == cid:
                continue
            dist = levenshtein_distance(parent, cand, max_dist=max_typo_distance)
            if 0 < dist <= max_typo_distance:
                if best_dist is None or dist < best_dist or (dist == best_dist and cand < (best_cid or "")):
                    best_dist = dist
                    best_cid = cand

        if best_cid is not None and best_dist is not None:
            anomalies.append({
                "conversation_id": cid,
                "slot": rec.get("slot") or None,
                "wave": rec.get("wave") or "root",
                "level": rec.get("level") or None,
                "parent_conversation_id": parent,
                "kind": "near_miss_typo",
                "suggested_parent_cid": best_cid,
                "edit_distance": best_dist,
            })
        else:
            anomalies.append({
                "conversation_id": cid,
                "slot": rec.get("slot") or None,
                "wave": rec.get("wave") or "root",
                "level": rec.get("level") or None,
                "parent_conversation_id": parent,
                "kind": "unknown_parent",
                "suggested_parent_cid": None,
                "edit_distance": None,
            })

    return anomalies


def compute_wave_deltas(waves_metrics: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute deterministic consecutive wave-over-wave RSI velocity and ROI deltas."""
    ordered = sorted(waves_metrics.keys(), key=_natural_wave_key)
    deltas: list[dict[str, Any]] = []

    def _sub_float(a: Any, b: Any, ndigits: int) -> float | None:
        if _is_number(a) and _is_number(b):
            return round(float(b) - float(a), ndigits)
        return None

    for idx in range(len(ordered) - 1):
        from_w = ordered[idx]
        to_w = ordered[idx + 1]
        fm = waves_metrics[from_w]
        tm = waves_metrics[to_w]
        fdt = fm.get("depth_telemetry") or {}
        tdt = tm.get("depth_telemetry") or {}
        deltas.append({
            "from_wave": from_w,
            "to_wave": to_w,
            "delta_l3_utilization_pct": _sub_float(fdt.get("l3_utilization_pct"), tdt.get("l3_utilization_pct"), 1),
            "delta_verifier_separation_rate": _sub_float(
                fdt.get("verifier_separation_rate"),
                tdt.get("verifier_separation_rate"),
                1,
            ),
            "delta_cost_per_verified_slice": _sub_float(
                fdt.get("cost_per_verified_slice"),
                tdt.get("cost_per_verified_slice"),
                4,
            ),
            "delta_conversations_total": int(tm.get("conversations_total") or 0) - int(fm.get("conversations_total") or 0),
            "delta_max_tree_depth": int(tdt.get("max_tree_depth") or 0) - int(fdt.get("max_tree_depth") or 0),
        })
    return deltas


def _normalize_tree_records(
    records: dict[str, dict[str, Any]] | list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    by_cid: dict[str, dict[str, Any]] = {}
    items = records.values() if isinstance(records, dict) else records
    for rec in items:
        if not isinstance(rec, dict):
            continue
        cid = str(rec.get("conversation_id") or "").strip()
        if cid:
            by_cid[cid] = rec
    return by_cid


def _tree_node_sort_key(rec: dict[str, Any]) -> tuple[int, tuple[tuple[int, int | str], ...], str, str, str]:
    lvl = _norm_level(rec.get("level"))
    lvl_rank = _LEVEL_BASE_DEPTH.get(lvl, 9)
    wave_key = _natural_wave_key(str(rec.get("wave") or "root"))
    ts = str(rec.get("launch_utc") or rec.get("created_utc") or "")
    slot = str(rec.get("slot") or "")
    cid = str(rec.get("conversation_id") or "")
    return (lvl_rank, wave_key, ts, slot, cid)


def _format_tree_node_label(rec: dict[str, Any]) -> str:
    cid = str(rec.get("conversation_id") or "")
    name = str(rec.get("slot") or "").strip() or (cid[:8] if cid else "unknown")
    lvl = _norm_level(rec.get("level")) or "?"
    role = _norm_role(rec.get("composable_role")) or _norm_role(rec.get("role")) or "?"
    model = str(rec.get("model") or "").strip() or "unrecorded"
    status = str(rec.get("status") or "").strip().lower() or (
        "handed_off" if rec.get("has_handoff") else "in_progress"
    )
    return f"{name} [{lvl}/{role} | {model} | {status}]"


def _build_tree_structure(
    records: dict[str, dict[str, Any]] | list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]], list[str]]:
    by_cid = _normalize_tree_records(records)
    children: dict[str, list[str]] = {}
    roots: list[str] = []

    for cid, rec in by_cid.items():
        parent = str(rec.get("parent_conversation_id") or "").strip()
        if not parent or parent not in by_cid or parent == cid:
            roots.append(cid)
        else:
            children.setdefault(parent, []).append(cid)

    roots.sort(key=lambda c: _tree_node_sort_key(by_cid[c]))
    for parent in children:
        children[parent].sort(key=lambda c: _tree_node_sort_key(by_cid[c]))

    # Ensure pure cycle components (no external root) are still attached deterministically.
    reachable: set[str] = set()
    stack = list(roots)
    while stack:
        cur = stack.pop()
        if cur in reachable:
            continue
        reachable.add(cur)
        stack.extend(children.get(cur, ()))
    remaining = sorted((c for c in by_cid if c not in reachable), key=lambda c: _tree_node_sort_key(by_cid[c]))
    for cid in remaining:
        if cid in reachable:
            continue
        roots.append(cid)
        stack = [cid]
        while stack:
            cur = stack.pop()
            if cur in reachable:
                continue
            reachable.add(cur)
            stack.extend(children.get(cur, ()))

    return by_cid, children, roots


def render_ascii_tree(records: dict[str, dict[str, Any]] | list[dict[str, Any]]) -> str:
    """Render a cycle-safe pure-ASCII L0 -> L1 -> L2 -> L3 hierarchy tree."""
    by_cid, children, roots = _build_tree_structure(records)
    if not by_cid:
        return "(no conversations)"

    lines: list[str] = []
    expanded: set[str] = set()

    def _walk(cid: str, prefix: str, is_last: bool, is_root: bool, ancestors: set[str]) -> None:
        label = _format_tree_node_label(by_cid[cid])
        connector = "" if is_root else ("\\-- " if is_last else "|-- ")
        if cid in ancestors:
            lines.append(f"{prefix}{connector}{label} [CYCLE]")
            return
        if cid in expanded:
            lines.append(f"{prefix}{connector}{label} [REF]")
            return
        lines.append(f"{prefix}{connector}{label}")
        expanded.add(cid)
        next_prefix = "" if is_root else (prefix + ("    " if is_last else "|   "))
        kids = children.get(cid, [])
        next_anc = ancestors | {cid}
        for idx, kid in enumerate(kids):
            _walk(kid, next_prefix, idx == len(kids) - 1, False, next_anc)

    for idx, root_cid in enumerate(roots):
        if root_cid in expanded:
            continue
        _walk(root_cid, "", idx == len(roots) - 1, True, set())
    return "\n".join(lines)


def _strip_internal_fields(metrics: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in metrics.items() if not k.startswith("_")}


def build_report(
    ops_dir: Path,
    *,
    min_samples: int = _DEFAULT_MIN_SAMPLES,
    cfg: dict[str, Any] | None = None,
    brain_dir: Path | None = None,
) -> dict[str, Any]:
    """Scan ops_dir and produce the complete structured RSI telemetry report."""
    if min_samples < 1:
        raise ValueError(f"min_samples must be >= 1, got {min_samples!r}")
    records_map, stats = scan_ops_dir(ops_dir, brain_dir=brain_dir)
    all_recs = list(records_map.values())
    depths_by_cid, cycles_detected = _compute_tree_depths(records_map)

    root_recs = [r for r in all_recs if r.get("wave") == "root"]
    wave_groups: dict[str, list[dict[str, Any]]] = {}
    for r in all_recs:
        w = r.get("wave") or "root"
        if w != "root":
            wave_groups.setdefault(w, []).append(r)

    waves_metrics: dict[str, dict[str, Any]] = {}
    for w in sorted(wave_groups, key=_natural_wave_key):
        waves_metrics[w] = _compute_group_metrics(
            wave_groups[w],
            scope=f"wave:{w}",
            all_records_by_cid=records_map,
            depths_by_cid=depths_by_cid,
            cycles_detected=cycles_detected,
        )

    root_metrics = _compute_group_metrics(
        root_recs,
        scope="root_l0",
        all_records_by_cid=records_map,
        depths_by_cid=depths_by_cid,
        cycles_detected=cycles_detected,
    )
    overall_metrics = _compute_group_metrics(
        all_recs,
        scope="overall",
        all_records_by_cid=records_map,
        depths_by_cid=depths_by_cid,
        cycles_detected=cycles_detected,
    )
    # Overall wall-clock is intentionally NOT mixed across root L0 + waves; report sum of wave windows separately.
    wave_wall_clocks = [wm["wall_clock_seconds"] for wm in waves_metrics.values() if wm["wall_clock_seconds"] is not None]
    overall_metrics["sum_wave_wall_clock_seconds"] = round(sum(wave_wall_clocks), 2) if wave_wall_clocks else None
    overall_metrics["wall_clock_seconds"] = None
    overall_metrics["parallelism_factor"] = None
    overall_metrics["window_note"] = "Computed per wave only (root/L0 shifts excluded from wave wall-clock and parallelism)."
    # Surface coverage metrics and MAST failure buckets on overall as well as discovery / top-level.
    overall_metrics["transcript_found_count"] = stats["transcript_found_count"]
    overall_metrics["transcript_backfilled_count"] = stats["transcript_backfilled_count"]
    overall_metrics["backfill_coverage_pct"] = stats["backfill_coverage_pct"]
    overall_metrics["telemetry_coverage_pct"] = stats["telemetry_coverage_pct"]
    mast_summary = dict((overall_metrics.get("depth_telemetry") or {}).get("mast_failure_buckets") or {})
    overall_metrics["mast_failure_buckets"] = mast_summary

    recommendations = _build_recommendations(waves_metrics, root_metrics, overall_metrics, all_recs)
    wave_deltas = compute_wave_deltas(waves_metrics)
    parent_cid_anomalies = detect_parent_cid_anomalies(records_map)
    role_scorecards = build_role_scorecards(all_recs, min_samples=min_samples)
    recommended_role_overrides = recommend_role_overrides(
        role_scorecards,
        min_samples=min_samples,
        cfg=cfg,
    )

    # Compact per-shift list (zero secrets, no local drive paths).
    shifts_summary: list[dict[str, Any]] = []
    for r in sorted(all_recs, key=lambda item: (item.get("wave") or "", item.get("launch_utc") or item.get("created_utc") or "", item.get("slot") or "")):
        start_dt, start_src = _record_start(r)
        end_dt, end_src = _record_end(r)
        dur = round((end_dt - start_dt).total_seconds(), 2) if (start_dt and end_dt and end_dt >= start_dt) else None
        shifts_summary.append({
            "conversation_id": r["conversation_id"],
            "parent_conversation_id": r["parent_conversation_id"] or None,
            "wave": r["wave"],
            "slot": r["slot"] or None,
            "level": r["level"] or None,
            "tree_depth": depths_by_cid.get(r["conversation_id"], 0),
            "role": r["composable_role"] or r["role"] or None,
            "model": r["model"] or None,
            "model_tier": _classify_model_tier(r["model"], level=r["level"]) if r["model"] else "unknown",
            "status": r["status"] or ("handed_off" if r["has_handoff"] else "in_progress"),
            "duration_seconds": dur,
            "start_source": start_src,
            "end_source": end_src,
            "steps": r["steps"],
            "step_source": r["step_source"],
            "compactions": r["compactions"],
            "compaction_source": r["compaction_source"],
            "tokens": r["tokens"],
            "token_estimate": r["token_estimate"],
            "token_estimate_source": r["token_estimate_source"],
            "has_transcript": r["has_transcript"],
            "transcript_backfilled": r["transcript_backfilled"],
            "transcript_exit_codes": r["transcript_exit_codes"],
            "error_message_count": r["error_message_count"],
            "trigger_level": r["trigger_level"] or None,
            "l3_children_count": r["l3_children_count"],
            "l3_subagents_count": r["l3_subagents_count"],
            "independent_verifier_used": r["independent_verifier_used"],
            "delegation_mode": r["delegation_mode"] or None,
            "mast_failure_buckets": dict(sorted((r.get("mast_failure_buckets") or {}).items())),
            "has_done": r["has_done"],
            "has_handoff": r["has_handoff"],
        })

    return {
        "schema_version": "1.0",
        "generated_utc": _utc_now_iso(),
        "ops_dir_name": ops_dir.resolve().name,
        "discovery": stats,
        "overall": _strip_internal_fields(overall_metrics),
        "root": _strip_internal_fields(root_metrics),
        "waves": {k: _strip_internal_fields(v) for k, v in waves_metrics.items()},
        "wave_deltas": wave_deltas,
        "mast_failure_buckets": mast_summary,
        "parent_cid_anomalies": parent_cid_anomalies,
        "recommendations": recommendations,
        "role_scorecards": role_scorecards,
        "recommended_role_overrides": recommended_role_overrides,
        "shifts": shifts_summary,
    }


def _fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "N/A"
    if seconds < 60:
        return f"{seconds:.1f}s"
    mins, rem = divmod(seconds, 60)
    if mins < 60:
        return f"{int(mins)}m {int(rem)}s ({seconds:.0f}s)"
    hrs, mins = divmod(mins, 60)
    return f"{int(hrs)}h {int(mins)}m ({seconds:.0f}s)"


def _fmt_optional_metric(val: Any, recorded: int, total: int, suffix: str = "") -> str:
    if recorded == 0 or val is None:
        return f"N/A (not recorded, {recorded}/{total})"
    return f"{val}{suffix} ({recorded}/{total})"


def render_markdown(report: dict[str, Any]) -> str:
    """Render structured RSI telemetry report as readable Markdown."""
    disc = report["discovery"]
    ov = report["overall"]
    root = report["root"]
    waves = report["waves"]

    ci_info = ov["ci_catch_rate"]
    ci_val_str = f"{ci_info['value'] * 100:.1f}%" if ci_info["value"] is not None else None
    st_info = ov["l0_l1_step_efficiency"]
    st_total_str = str(st_info["l0_l1_steps_total"]) if st_info["l0_l1_steps_total"] is not None else None

    lines: list[str] = [
        f"# Fractalpus RSI Telemetry Report (`{report['ops_dir_name']}`)",
        "",
        f"- **Generated (UTC):** `{report['generated_utc']}`",
        (
            f"- **Artifacts Scanned:** `{disc['registries_scanned']}` registries/manifests, "
            f"`{disc['done_files_scanned']}` DONE files, `{disc['handoff_files_scanned']}` handoffs, "
            f"`{disc['pcp_cards_deduped_count']}` unique PCP cards "
            f"(`{disc['pcp_cards_raw_files']}` raw files, `{disc['pcp_duplicates_removed']}` duplicates removed)"
        ),
        f"- **Unique Conversations:** `{disc['unique_conversations']}` | **Warnings:** `{len(disc['warnings'])}`",
        (
            f"- **Transcript Backfill Coverage:** `{disc.get('backfill_coverage_pct', 0.0):.1f}%` "
            f"(`{disc.get('transcript_found_count', 0)}/{disc['unique_conversations']}` found, "
            f"`{disc.get('transcript_backfilled_count', 0)}` backfilled) | "
            f"**Telemetry Coverage:** `{disc.get('telemetry_coverage_pct', 0.0):.1f}%`"
        ),
        "",
        "## Overall Summary (All Unique Conversations)",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Unique conversations | {ov['conversations_total']} |",
        f"| Completed DONE sentinels | {ov['completed_done_count']} (explicit issue IDs: {ov['completed_issue_ids_count']}) |",
        f"| Sum of wave wall-clock windows | {_fmt_duration(ov.get('sum_wave_wall_clock_seconds'))} *(L0/root excluded)* |",
        f"| Model recorded coverage | {ov['model_tier_mix']['coverage']['recorded']}/{ov['model_tier_mix']['coverage']['total']} |",
        f"| Shift handoffs / rotation rate | {ov['rotation']['shift_handoffs_count']} / {ov['rotation']['rotation_rate'] if ov['rotation']['rotation_rate'] is not None else 'N/A'} |",
        f"| Avg compactions / shift | {_fmt_optional_metric(ov['compactions']['avg_per_shift'], ov['compactions']['recorded_count'], ov['compactions']['total_count'])} |",
        (
            f"| CI catch rate | "
            f"{_fmt_optional_metric(ci_val_str, ci_info['reported_count'], ci_info['total_count'])}"
            f" *(text CI-failure mentions: {ci_info['text_failure_mentions']})* |"
        ),
        (
            f"| L0/L1 step efficiency (done/step) | "
            f"{_fmt_optional_metric(st_info['value'], st_info['l0_l1_steps_recorded_count'], st_info['l0_l1_total_count'])}"
            f" *(total L0/L1 steps: {st_total_str if st_total_str is not None else 'N/A'})* |"
        ),
    ]

    o2s = ov["ops_to_strategy_ratio"]
    if o2s["method"] == "explicit_steps":
        o2s_txt = _fmt_optional_metric(o2s["value"], o2s["recorded_count"], o2s["total_count"], " [explicit_steps]")
    else:
        val_txt = f"{o2s['value']:.2f}" if o2s["value"] is not None else "N/A"
        o2s_txt = (
            f"{val_txt} [conversation_proxy: {o2s['ops_conversations']} ops / "
            f"{o2s['strategy_conversations']} strategy, {o2s['unclassified_conversations']} unclassified; "
            f"explicit steps 0/{o2s['total_count']}]"
        )
    lines.append(f"| Ops-to-strategy ratio | {o2s_txt} |")

    lines.extend([
        "",
        "## Per-Wave Breakdown *(Root/L0 Excluded from Wave Timing)*",
        "",
        "| Wave | Convs | Done | Wall-Clock | Parallelism | Peak Conc. | Paired Dur. Coverage | Steps (L0/L1) |",
        "| --- | ---: | ---: | --- | ---: | ---: | ---: | --- |",
    ])
    if waves:
        for wname in sorted(waves, key=_natural_wave_key):
            wm = waves[wname]
            pf = f"{wm['parallelism_factor']:.2f}x" if wm["parallelism_factor"] is not None else "N/A"
            pk = str(wm["max_concurrent_shifts"]) if wm["max_concurrent_shifts"] is not None else "N/A"
            cov = f"{wm['paired_duration_coverage']['recorded']}/{wm['paired_duration_coverage']['total']}"
            st_eff = wm["l0_l1_step_efficiency"]
            st_txt = _fmt_optional_metric(
                st_eff["l0_l1_steps_total"],
                st_eff["l0_l1_steps_recorded_count"],
                st_eff["l0_l1_total_count"],
            )
            lines.append(
                f"| `{wname}` | {wm['conversations_total']} | {wm['completed_done_count']} | "
                f"{_fmt_duration(wm['wall_clock_seconds'])} | {pf} | {pk} | {cov} | {st_txt} |"
            )
    else:
        lines.append("| *(no wave directories detected)* | 0 | 0 | N/A | N/A | N/A | 0/0 | N/A |")

    # Depth & L3 Delegation Telemetry.
    ov_dt = ov.get("depth_telemetry") or {}
    lines.extend([
        "",
        "## Depth & L3 Delegation Telemetry",
        "",
        "| Scope | Max Depth | L3 Convs | L3 Util | Verifier Sep | Cost/Slice | Delegation Modes | Tier Esc. | Role Override |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: |",
    ])

    def _dt_row(label: str, dt: dict[str, Any]) -> str:
        cpvs = f"{dt['cost_per_verified_slice']:.2f}" if dt.get("cost_per_verified_slice") is not None else "N/A"
        modes = json.dumps(dt.get("delegation_modes") or {}, sort_keys=True)
        esc = f"{dt['tier_escalation_rate'] * 100:.1f}%" if dt.get("tier_escalation_rate") is not None else "N/A"
        ovr = f"{dt['role_override_rate'] * 100:.1f}%" if dt.get("role_override_rate") is not None else "N/A"
        return (
            f"| `{label}` | {dt.get('max_tree_depth', 0)} | {dt.get('l3_conversations_count', 0)} | "
            f"{dt.get('l3_utilization_pct', 0.0):.1f}% | {dt.get('verifier_separation_rate', 0.0):.1f}% | "
            f"{cpvs} | `{modes}` | {esc} | {ovr} |"
        )

    lines.append(_dt_row("overall", ov_dt))
    for wname in sorted(waves, key=_natural_wave_key):
        wm = waves[wname]
        lines.append(_dt_row(wname, wm.get("depth_telemetry") or {}))
    if ov_dt.get("mast_failure_buckets"):
        lines.append("")
        lines.append(f"- **MAST Failure Buckets (Overall):** `{json.dumps(ov_dt['mast_failure_buckets'], sort_keys=True)}`")

    # Wave-over-Wave Deltas.
    wave_deltas = report.get("wave_deltas") or []
    lines.extend([
        "",
        "## Wave-over-Wave Delta",
        "",
        "| Transition | d L3 Util (pp) | d Verifier Sep (pp) | d Cost/Slice | d Convs | d Max Depth |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ])
    def _fmt_signed(val: Any, fmt: str) -> str:
        if not _is_number(val):
            return "N/A"
        fval = float(val)
        return f"{fval:+{fmt}}"

    if wave_deltas:
        for wd in wave_deltas:
            lines.append(
                f"| `{wd['from_wave']} -> {wd['to_wave']}` | "
                f"{_fmt_signed(wd.get('delta_l3_utilization_pct'), '.1f')} | "
                f"{_fmt_signed(wd.get('delta_verifier_separation_rate'), '.1f')} | "
                f"{_fmt_signed(wd.get('delta_cost_per_verified_slice'), '.4f')} | "
                f"{wd['delta_conversations_total']:+d} | "
                f"{wd['delta_max_tree_depth']:+d} |"
            )
    else:
        lines.append("| *(fewer than 2 waves)* | N/A | N/A | N/A | N/A | N/A |")

    # Root / L0 section.
    root_st = root["l0_l1_step_efficiency"]
    root_src = ", ".join(f"{k}:{v}" for k, v in root_st["step_sources"].items()) or "none"
    lines.extend([
        "",
        "## Root / L0 Shifts",
        "",
        f"- **Conversations:** `{root['conversations_total']}` | **Handoffs:** `{root['rotation']['shift_handoffs_count']}` | **Trigger Levels:** `{root['rotation']['trigger_levels'] or {}}`",
        f"- **L0/L1 Steps Recorded:** {_fmt_optional_metric(root_st['l0_l1_steps_total'], root_st['l0_l1_steps_recorded_count'], root_st['l0_l1_total_count'])} *(sources: {root_src})*",
        f"- **Wall-Clock (root-only):** {_fmt_duration(root['wall_clock_seconds'])} *(paired: {root['paired_duration_coverage']['recorded']}/{root['paired_duration_coverage']['total']})*",
    ])

    # Model-tier cost mix.
    lines.extend([
        "",
        "## Model-Tier Cost Mix (Overall)",
        "",
        "| Tier | Count | Share |",
        "| --- | ---: | ---: |",
    ])
    for tier, info in sorted(ov["model_tier_mix"]["by_tier"].items()):
        lines.append(f"| `{tier}` | {info['count']} | {info['pct']:.1f}% |")

    lines.extend([
        "",
        "| Model | Count | Share |",
        "| --- | ---: | ---: |",
    ])
    for model, info in sorted(ov["model_tier_mix"]["by_model"].items()):
        lines.append(f"| `{model}` | {info['count']} | {info['pct']:.1f}% |")

    # Per-Role Scorecards.
    scorecards = report.get("role_scorecards") or {}
    rec_overrides = report.get("recommended_role_overrides") or {}
    lines.extend([
        "",
        "## Per-Role Scorecards",
        "",
        "| Role | N (Term) | Success | Dur (Med / P90) | Steps (Mean) | Comp. (Mean) | Cost (Total / Mean) | Tokens (Total) | Conf. | Rec. Tier |",
        "| --- | ---: | ---: | --- | ---: | ---: | --- | ---: | --- | --- |",
    ])
    if scorecards:
        for rname, sc in sorted(scorecards.items()):
            sr = f"{sc['success_rate'] * 100:.1f}%" if sc.get("success_rate") is not None else "N/A"
            dur = sc.get("duration_seconds") or {}
            if dur.get("recorded", 0) > 0:
                dur_txt = f"{_fmt_duration(dur.get('median'))} / {_fmt_duration(dur.get('p90'))}"
            else:
                dur_txt = "N/A"
            st = sc.get("steps") or {}
            st_txt = f"{st['mean']:.1f}" if st.get("recorded", 0) > 0 and st.get("mean") is not None else "N/A"
            cp = sc.get("compactions") or {}
            cp_txt = f"{cp['mean']:.2f}" if cp.get("recorded", 0) > 0 and cp.get("mean") is not None else "N/A"
            cu = sc.get("cost_usd") or {}
            if cu.get("recorded", 0) > 0 and cu.get("total") is not None:
                cu_txt = f"${cu['total']:.4f} / ${cu['mean']:.4f}"
            else:
                cu_txt = "N/A"
            tk = sc.get("tokens") or {}
            tk_txt = str(tk["total"]) if tk.get("recorded", 0) > 0 and tk.get("total") is not None else "N/A"
            rec_tier = f"`{sc['recommended_tier']}`" if sc.get("recommended_tier") else "N/A"
            lines.append(
                f"| `{rname}` | {sc['sample_size']} ({sc['terminal_count']}) | {sr} | {dur_txt} | "
                f"{st_txt} | {cp_txt} | {cu_txt} | {tk_txt} | `{sc['confidence']}` | {rec_tier} |"
            )
    else:
        lines.append("| *(no role records)* | 0 (0) | N/A | N/A | N/A | N/A | N/A | N/A | `none` | N/A |")

    if rec_overrides:
        ov_map = rec_overrides.get("role_overrides") or {}
        skipped = rec_overrides.get("skipped_low_confidence") or []
        lines.append("")
        lines.append(
            f"- **Recommended `models.role_overrides`** (`min_samples={rec_overrides.get('min_samples', _DEFAULT_MIN_SAMPLES)}`): "
            f"`{json.dumps(ov_map, sort_keys=True)}`"
        )
        if skipped:
            lines.append(f"- **Skipped (low confidence):** {', '.join(f'`{r}`' for r in skipped)}")

    # Recommendations.
    lines.extend([
        "",
        "## Top RSI Bottleneck Recommendations",
        "",
    ])
    for idx, rec in enumerate(report["recommendations"], start=1):
        lines.append(f"{idx}. **[{rec['priority']}] ({rec['category']})** {rec['finding']} — *Action:* {rec['action']}")

    # Parent-CID Integrity Alerts.
    anomalies = report.get("parent_cid_anomalies") or []
    lines.extend([
        "",
        "## Parent-CID Integrity Alerts",
        "",
    ])
    if anomalies:
        lines.extend([
            "| Slot / CID | Wave | Level | Parent CID | Kind | Suggested Parent | Edit Dist |",
            "| --- | --- | --- | --- | --- | --- | ---: |",
        ])
        for an in anomalies:
            lbl = an.get("slot") or str(an.get("conversation_id") or "")[:8]
            sugg = f"`{an['suggested_parent_cid']}`" if an.get("suggested_parent_cid") else "N/A"
            ed = str(an["edit_distance"]) if an.get("edit_distance") is not None else "N/A"
            lines.append(
                f"| `{lbl}` | `{an.get('wave') or 'root'}` | `{an.get('level') or '?'}` | "
                f"`{an.get('parent_conversation_id')}` | `{an.get('kind')}` | {sugg} | {ed} |"
            )
    else:
        lines.append("- None detected (all non-L0 parent references resolve).")

    # 4-Tier ASCII Hierarchy Tree.
    lines.extend([
        "",
        "## 4-Tier Hierarchy Tree",
        "",
        "```text",
        render_ascii_tree(report.get("shifts") or []),
        "```",
    ])

    if disc["warnings"]:
        lines.extend(["", "## Warnings", ""])
        for w in disc["warnings"]:
            lines.append(f"- `{w}`")

    lines.append("")
    return "\n".join(lines)


def render_text(report: dict[str, Any]) -> str:
    """Render structured RSI telemetry report as concise plain text."""
    disc = report["discovery"]
    ov = report["overall"]
    ov_dt = ov.get("depth_telemetry") or {}
    waves = report.get("waves") or {}
    wave_deltas = report.get("wave_deltas") or []
    anomalies = report.get("parent_cid_anomalies") or []
    cpvs = f"{ov_dt['cost_per_verified_slice']:.2f}" if ov_dt.get("cost_per_verified_slice") is not None else "N/A"

    lines: list[str] = [
        f"Fractalpus RSI Telemetry Report ({report['ops_dir_name']})",
        f"Generated (UTC): {report['generated_utc']}",
        f"Unique Conversations: {disc['unique_conversations']} | Completed DONE: {ov['completed_done_count']} | Warnings: {len(disc['warnings'])}",
        (
            f"Coverage: backfill={disc.get('backfill_coverage_pct', 0.0):.1f}% "
            f"({disc.get('transcript_found_count', 0)}/{disc['unique_conversations']} found, "
            f"{disc.get('transcript_backfilled_count', 0)} backfilled) | "
            f"telemetry={disc.get('telemetry_coverage_pct', 0.0):.1f}%"
        ),
        (
            f"KPIs: max_tree_depth={ov_dt.get('max_tree_depth', 0)} | "
            f"l3_utilization_pct={ov_dt.get('l3_utilization_pct', 0.0):.1f}% | "
            f"verifier_separation_rate={ov_dt.get('verifier_separation_rate', 0.0):.1f}% | "
            f"cost_per_verified_slice={cpvs}"
        ),
        "",
        "Waves:",
    ]
    if waves:
        for wname in sorted(waves, key=_natural_wave_key):
            wm = waves[wname]
            dt = wm.get("depth_telemetry") or {}
            lines.append(
                f"  - {wname}: convs={wm['conversations_total']} done={wm['completed_done_count']} "
                f"max_depth={dt.get('max_tree_depth', 0)} l3_util={dt.get('l3_utilization_pct', 0.0):.1f}% "
                f"verifier_sep={dt.get('verifier_separation_rate', 0.0):.1f}%"
            )
    else:
        lines.append("  (none)")

    if wave_deltas:
        lines.extend(["", "Wave Deltas:"])
        for wd in wave_deltas:
            dl3 = f"{wd['delta_l3_utilization_pct']:+.1f}pp" if _is_number(wd.get("delta_l3_utilization_pct")) else "N/A"
            dvs = f"{wd['delta_verifier_separation_rate']:+.1f}pp" if _is_number(wd.get("delta_verifier_separation_rate")) else "N/A"
            dcp = f"{wd['delta_cost_per_verified_slice']:+.4f}" if _is_number(wd.get("delta_cost_per_verified_slice")) else "N/A"
            lines.append(
                f"  - {wd['from_wave']} -> {wd['to_wave']}: dL3={dl3} dVerSep={dvs} "
                f"dCost={dcp} dConvs={wd['delta_conversations_total']:+d} dDepth={wd['delta_max_tree_depth']:+d}"
            )

    mast_overall = report.get("mast_failure_buckets") or ov_dt.get("mast_failure_buckets") or {}
    if mast_overall:
        lines.extend(["", f"MAST Failure Buckets: {json.dumps(mast_overall, sort_keys=True)}"])

    lines.extend(["", f"Parent-CID Anomalies ({len(anomalies)}):"])
    if anomalies:
        for an in anomalies:
            lbl = an.get("slot") or str(an.get("conversation_id") or "")[:8]
            extra = (
                f" -> suggest {an['suggested_parent_cid']} (dist={an['edit_distance']})"
                if an.get("suggested_parent_cid")
                else ""
            )
            lines.append(f"  - [{an['kind']}] {lbl} ({an.get('wave')}) parent={an['parent_conversation_id']}{extra}")
    else:
        lines.append("  (none)")

    lines.extend(["", "Recommendations:"])
    for idx, rec in enumerate(report.get("recommendations") or [], start=1):
        lines.append(f"  {idx}. [{rec['priority']}] ({rec['category']}) {rec['finding']}")

    lines.extend(["", "Hierarchy Tree:", render_ascii_tree(report.get("shifts") or []), ""])
    return "\n".join(lines)


def _render_wave_svg_chart(waves: dict[str, dict[str, Any]]) -> str:
    """Build a self-contained pure SVG grouped bar + sparkline chart for wave metrics."""
    esc = _html.escape
    ordered = sorted(waves.keys(), key=_natural_wave_key)
    if not ordered:
        return '<div class="empty">No wave directories detected yet.</div>'

    width = max(560, 110 + len(ordered) * 96)
    height = 240
    pad_l, pad_r, pad_t, pad_b = 52, 24, 30, 56
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    group_w = plot_w / len(ordered)
    bar_w = min(24.0, max(10.0, group_w * 0.28))

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
        'role="img" aria-label="Wave-over-wave L3 utilization and verifier separation chart">',
        '<rect x="0" y="0" width="100%" height="100%" rx="10" fill="#0f172a"/>',
    ]

    # Grid lines (0%, 25%, 50%, 75%, 100%).
    for tick in (0, 25, 50, 75, 100):
        y = pad_t + plot_h - (tick / 100.0) * plot_h
        parts.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" '
            'stroke="#1e293b" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" '
            f'fill="#94a3b8" font-size="11">{tick}%</text>'
        )

    l3_points: list[str] = []
    vs_points: list[str] = []
    for idx, wname in enumerate(ordered):
        dt = (waves[wname].get("depth_telemetry") or {})
        l3_val = max(0.0, min(100.0, float(dt.get("l3_utilization_pct") or 0.0)))
        vs_val = max(0.0, min(100.0, float(dt.get("verifier_separation_rate") or 0.0)))
        cx = pad_l + idx * group_w + group_w / 2.0

        l3_h = (l3_val / 100.0) * plot_h
        vs_h = (vs_val / 100.0) * plot_h
        l3_y = pad_t + plot_h - l3_h
        vs_y = pad_t + plot_h - vs_h

        parts.append(
            f'<rect x="{cx - bar_w - 2:.1f}" y="{l3_y:.1f}" width="{bar_w:.1f}" height="{l3_h:.1f}" '
            f'rx="3" fill="#38bdf8"><title>{esc(wname)} L3 Utilization: {l3_val:.1f}%</title></rect>'
        )
        parts.append(
            f'<rect x="{cx + 2:.1f}" y="{vs_y:.1f}" width="{bar_w:.1f}" height="{vs_h:.1f}" '
            f'rx="3" fill="#34d399"><title>{esc(wname)} Verifier Separation: {vs_val:.1f}%</title></rect>'
        )
        l3_points.append(f"{cx - bar_w / 2.0 - 2:.1f},{l3_y:.1f}")
        vs_points.append(f"{cx + bar_w / 2.0 + 2:.1f},{vs_y:.1f}")

        parts.append(
            f'<text x="{cx:.1f}" y="{height - pad_b + 18}" text-anchor="middle" '
            f'fill="#e2e8f0" font-size="11">{esc(wname)}</text>'
        )
        parts.append(
            f'<text x="{cx:.1f}" y="{height - pad_b + 33}" text-anchor="middle" '
            f'fill="#64748b" font-size="10">d={int(dt.get("max_tree_depth") or 0)}</text>'
        )

    if len(ordered) >= 2:
        parts.append(
            f'<polyline fill="none" stroke="#7dd3fc" stroke-width="2" points="{" ".join(l3_points)}"/>'
        )
        parts.append(
            f'<polyline fill="none" stroke="#6ee7b7" stroke-width="2" stroke-dasharray="4 3" points="{" ".join(vs_points)}"/>'
        )

    # Legend.
    parts.extend([
        f'<rect x="{pad_l}" y="9" width="10" height="10" rx="2" fill="#38bdf8"/>',
        f'<text x="{pad_l + 15}" y="18" fill="#cbd5e1" font-size="11">L3 Utilization (%)</text>',
        f'<rect x="{pad_l + 145}" y="9" width="10" height="10" rx="2" fill="#34d399"/>',
        f'<text x="{pad_l + 160}" y="18" fill="#cbd5e1" font-size="11">Verifier Separation (%)</text>',
        "</svg>",
    ])
    return "".join(parts)


def _render_html_tree(records: dict[str, dict[str, Any]] | list[dict[str, Any]]) -> str:
    """Render a cycle-safe expandable HTML <details> 4-tier hierarchy tree."""
    esc = _html.escape
    by_cid, children, roots = _build_tree_structure(records)
    if not by_cid:
        return '<div class="empty">No conversations found.</div>'

    expanded: set[str] = set()

    def _node_badge(rec: dict[str, Any]) -> str:
        cid = str(rec.get("conversation_id") or "")
        name = str(rec.get("slot") or "").strip() or (cid[:8] if cid else "unknown")
        lvl = _norm_level(rec.get("level")) or "?"
        role = _norm_role(rec.get("composable_role")) or _norm_role(rec.get("role")) or "?"
        model = str(rec.get("model") or "").strip() or "unrecorded"
        status = str(rec.get("status") or "").strip().lower() or (
            "handed_off" if rec.get("has_handoff") else "in_progress"
        )
        lvl_cls = f"lvl-{lvl.lower()}" if lvl in {"L0", "L1", "L2", "L3"} else "lvl-other"
        return (
            f'<span class="node-label">{esc(name)}</span> '
            f'<span class="badge {esc(lvl_cls)}">{esc(lvl)}/{esc(role)}</span> '
            f'<span class="badge muted">{esc(model)}</span> '
            f'<span class="badge status">{esc(status)}</span>'
        )

    def _walk(cid: str, ancestors: set[str]) -> str:
        rec = by_cid[cid]
        if cid in ancestors:
            return f'<li class="tree-leaf">{_node_badge(rec)} <span class="badge warn">CYCLE</span></li>'
        if cid in expanded:
            return f'<li class="tree-leaf">{_node_badge(rec)} <span class="badge muted">REF</span></li>'
        expanded.add(cid)
        kids = children.get(cid, [])
        if not kids:
            return f'<li class="tree-leaf">{_node_badge(rec)}</li>'
        lvl = _norm_level(rec.get("level"))
        open_attr = " open" if lvl in {"L0", "L1"} else ""
        next_anc = ancestors | {cid}
        kids_html = "".join(_walk(kid, next_anc) for kid in kids)
        return (
            f'<li class="tree-branch"><details{open_attr}>'
            f'<summary>{_node_badge(rec)} <span class="child-count">({len(kids)})</span></summary>'
            f'<ul class="tree-list">{kids_html}</ul></details></li>'
        )

    root_items = "".join(_walk(rcid, set()) for rcid in roots if rcid not in expanded)
    return f'<ul class="tree-list tree-root">{root_items}</ul>'


def render_html(report: dict[str, Any]) -> str:
    """Render a self-contained single-file zero-CDN dark-mode interactive HTML Swarm Cockpit."""
    esc = _html.escape
    disc = report["discovery"]
    ov = report["overall"]
    ov_dt = ov.get("depth_telemetry") or {}
    waves = report.get("waves") or {}
    wave_deltas = report.get("wave_deltas") or []
    anomalies = report.get("parent_cid_anomalies") or []
    recs = report.get("recommendations") or []
    shifts = report.get("shifts") or []

    cpvs_str = f"{ov_dt['cost_per_verified_slice']:.2f}" if ov_dt.get("cost_per_verified_slice") is not None else "N/A"
    max_depth = int(ov_dt.get("max_tree_depth") or 0)
    l3_util = float(ov_dt.get("l3_utilization_pct") or 0.0)
    ver_sep = float(ov_dt.get("verifier_separation_rate") or 0.0)

    def _fmt_delta_cell(val: Any, suffix: str = "", fmt: str = ".1f") -> str:
        if not _is_number(val):
            return '<span class="muted-txt">N/A</span>'
        fv = float(val)
        cls = "delta-pos" if fv > 0 else ("delta-neg" if fv < 0 else "muted-txt")
        return f'<span class="{cls}">{fv:+{fmt}}{esc(suffix)}</span>'

    # Wave deltas rows.
    if wave_deltas:
        delta_rows = "".join(
            f"<tr>"
            f"<td><code>{esc(wd['from_wave'])} &rarr; {esc(wd['to_wave'])}</code></td>"
            f"<td class=\"num\">{_fmt_delta_cell(wd.get('delta_l3_utilization_pct'), 'pp', '.1f')}</td>"
            f"<td class=\"num\">{_fmt_delta_cell(wd.get('delta_verifier_separation_rate'), 'pp', '.1f')}</td>"
            f"<td class=\"num\">{_fmt_delta_cell(wd.get('delta_cost_per_verified_slice'), '', '.4f')}</td>"
            f"<td class=\"num\">{int(wd['delta_conversations_total']):+d}</td>"
            f"<td class=\"num\">{int(wd['delta_max_tree_depth']):+d}</td>"
            f"</tr>"
            for wd in wave_deltas
        )
    else:
        delta_rows = '<tr><td colspan="6" class="empty">Fewer than 2 waves available for delta comparison.</td></tr>'

    # Level breakdown rows.
    by_level = ov.get("by_level") or {}
    lvl_total = max(1, int(ov.get("conversations_total") or 0))
    level_rows = "".join(
        f"<tr><td><span class=\"badge lvl-{esc(lvl.lower() if lvl in {'L0','L1','L2','L3'} else 'other')}\">{esc(lvl)}</span></td>"
        f"<td class=\"num\">{cnt}</td>"
        f"<td class=\"num\">{(cnt / lvl_total) * 100.0:.1f}%</td>"
        f"<td><div class=\"bar\"><div class=\"bar-fill\" style=\"width:{min(100.0, (cnt / lvl_total) * 100.0):.1f}%\"></div></div></td></tr>"
        for lvl, cnt in sorted(by_level.items())
    ) or '<tr><td colspan="4" class="empty">No level records.</td></tr>'

    # Model-tier breakdown rows.
    by_tier = ((ov.get("model_tier_mix") or {}).get("by_tier") or {})
    tier_rows = "".join(
        f"<tr><td><code>{esc(tier)}</code></td>"
        f"<td class=\"num\">{info['count']}</td>"
        f"<td class=\"num\">{info['pct']:.1f}%</td>"
        f"<td><div class=\"bar\"><div class=\"bar-fill alt\" style=\"width:{min(100.0, float(info['pct'])):.1f}%\"></div></div></td></tr>"
        for tier, info in sorted(by_tier.items())
    ) or '<tr><td colspan="4" class="empty">No model tier records.</td></tr>'

    # Anomaly badges.
    if anomalies:
        anomaly_html = "".join(
            f'<div class="alert-row">'
            f'<span class="badge {"warn" if an.get("kind") == "near_miss_typo" else "crit"}">{esc(an.get("kind"))}</span> '
            f'<code>{esc(an.get("slot") or str(an.get("conversation_id") or "")[:8])}</code> '
            f'<span class="muted-txt">({esc(an.get("wave") or "root")}, {esc(an.get("level") or "?")})</span> '
            f'parent=<code>{esc(an.get("parent_conversation_id"))}</code>'
            + (
                f' &rarr; suggested=<code>{esc(an["suggested_parent_cid"])}</code> '
                f'<span class="badge info">dist={int(an["edit_distance"])}</span>'
                if an.get("suggested_parent_cid")
                else ""
            )
            + "</div>"
            for an in anomalies
        )
    else:
        anomaly_html = '<div class="alert-ok"><span class="badge ok">OK</span> Zero parent-CID anomalies detected.</div>'

    # Recommendations.
    rec_html = "".join(
        f'<div class="rec-card">'
        f'<span class="badge {"crit" if r["priority"] == "P0" else ("warn" if r["priority"] == "P1" else "info")}">{esc(r["priority"])}</span> '
        f'<span class="badge muted">{esc(r["category"])}</span> '
        f'<div class="rec-body"><strong>{esc(r["finding"])}</strong>'
        f'<div class="rec-action">Action: {esc(r["action"])}</div></div></div>'
        for r in recs
    ) or '<div class="empty">No recommendations.</div>'

    # MAST Failure Buckets summary.
    mast_overall = report.get("mast_failure_buckets") or ov_dt.get("mast_failure_buckets") or {}
    if mast_overall:
        mast_html = " ".join(
            f'<span class="badge warn"><code>{esc(k)}</code>: {int(v)}</span>'
            for k, v in sorted(mast_overall.items())
        )
    else:
        mast_html = '<div class="alert-ok"><span class="badge ok">OK</span> Zero MAST failure buckets triggered.</div>'

    svg_chart = _render_wave_svg_chart(waves)
    tree_html = _render_html_tree(shifts)
    ascii_tree = esc(render_ascii_tree(shifts))

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fractalpus Swarm RSI Cockpit - {esc(report['ops_dir_name'])}</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #0b1020;
    --card: #11182c;
    --border: #1e293b;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --ok: #34d399;
    --warn: #fbbf24;
    --crit: #f87171;
    --violet: #a78bfa;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 24px;
    background: var(--bg);
    color: var(--text);
    font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    line-height: 1.45;
  }}
  .wrap {{ max-width: 1180px; margin: 0 auto; }}
  header {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: baseline;
    gap: 12px;
    margin-bottom: 20px;
    padding-bottom: 14px;
    border-bottom: 1px solid var(--border);
  }}
  h1 {{ margin: 0; font-size: 1.5rem; letter-spacing: -0.02em; }}
  h2 {{ margin: 0 0 12px; font-size: 1.05rem; color: #f1f5f9; }}
  .meta {{ color: var(--muted); font-size: 0.85rem; }}
  .kpis {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
    gap: 14px;
    margin-bottom: 18px;
  }}
  .kpi {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
  }}
  .kpi-label {{ color: var(--muted); font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.06em; }}
  .kpi-value {{ font-size: 1.9rem; font-weight: 700; margin-top: 6px; color: var(--accent); }}
  .kpi-sub {{ color: var(--muted); font-size: 0.8rem; margin-top: 4px; }}
  .grid-2 {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
    gap: 14px;
    margin-bottom: 18px;
  }}
  .panel {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
    margin-bottom: 18px;
  }}
  .grid-2 .panel {{ margin-bottom: 0; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.88rem; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }}
  th {{ color: var(--muted); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; }}
  td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  code {{
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    background: #0f172a;
    padding: 2px 5px;
    border-radius: 5px;
    font-size: 0.84em;
    color: #bae6fd;
  }}
  .bar {{ height: 8px; background: #0f172a; border-radius: 999px; overflow: hidden; min-width: 80px; }}
  .bar-fill {{ height: 100%; background: var(--accent); }}
  .bar-fill.alt {{ background: var(--violet); }}
  .badge {{
    display: inline-block;
    font-size: 0.74rem;
    padding: 2px 7px;
    border-radius: 999px;
    font-weight: 600;
    border: 1px solid transparent;
    vertical-align: middle;
  }}
  .badge.ok {{ background: rgba(52,211,153,.14); color: var(--ok); border-color: rgba(52,211,153,.35); }}
  .badge.warn {{ background: rgba(251,191,36,.14); color: var(--warn); border-color: rgba(251,191,36,.35); }}
  .badge.crit {{ background: rgba(248,113,113,.14); color: var(--crit); border-color: rgba(248,113,113,.35); }}
  .badge.info {{ background: rgba(56,189,248,.14); color: var(--accent); border-color: rgba(56,189,248,.35); }}
  .badge.muted {{ background: #1e293b; color: var(--muted); }}
  .badge.status {{ background: #0f172a; color: #cbd5e1; border-color: #334155; }}
  .badge.lvl-l0 {{ background: rgba(167,139,250,.18); color: #ddd6fe; }}
  .badge.lvl-l1 {{ background: rgba(56,189,248,.18); color: #bae6fd; }}
  .badge.lvl-l2 {{ background: rgba(52,211,153,.18); color: #a7f3d0; }}
  .badge.lvl-l3 {{ background: rgba(251,191,36,.18); color: #fde68a; }}
  .badge.lvl-other {{ background: #1e293b; color: #cbd5e1; }}
  .delta-pos {{ color: var(--ok); font-weight: 600; }}
  .delta-neg {{ color: var(--crit); font-weight: 600; }}
  .muted-txt {{ color: var(--muted); }}
  .empty {{ color: var(--muted); font-style: italic; padding: 8px 0; }}
  .alert-row, .rec-card {{
    padding: 10px 12px;
    border-radius: 8px;
    background: #0f172a;
    border: 1px solid var(--border);
    margin-bottom: 8px;
  }}
  .alert-ok {{ padding: 10px 12px; border-radius: 8px; background: rgba(52,211,153,.08); border: 1px solid rgba(52,211,153,.25); }}
  .rec-body {{ margin-top: 6px; }}
  .rec-action {{ color: var(--muted); font-size: 0.85rem; margin-top: 3px; }}
  .tree-list {{ list-style: none; padding-left: 20px; margin: 6px 0; border-left: 1px dashed #334155; }}
  .tree-root {{ padding-left: 0; border-left: none; }}
  .tree-leaf, .tree-branch {{ margin: 5px 0; }}
  summary {{ cursor: pointer; padding: 3px 0; }}
  .node-label {{ font-weight: 600; color: #f8fafc; }}
  .child-count {{ color: var(--muted); font-size: 0.78rem; }}
  pre.ascii {{
    background: #0f172a;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 12px;
    overflow-x: auto;
    font-size: 0.8rem;
    color: #cbd5e1;
  }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Fractalpus Swarm RSI Cockpit</h1>
      <div class="meta">Ops Dir: <code>{esc(report['ops_dir_name'])}</code> &middot; Generated UTC: <code>{esc(report['generated_utc'])}</code></div>
    </div>
    <div>
      <span class="badge info">{int(disc['unique_conversations'])} conversations</span>
      <span class="badge ok">{int(ov['completed_done_count'])} done</span>
      <span class="badge {'warn' if anomalies else 'ok'}">{len(anomalies)} anomalies</span>
    </div>
  </header>

  <section class="kpis">
    <div class="kpi">
      <div class="kpi-label">max_tree_depth</div>
      <div class="kpi-value">{max_depth}</div>
      <div class="kpi-sub">Cycles detected: {int(ov_dt.get('cycles_detected') or 0)}</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">l3_utilization_pct</div>
      <div class="kpi-value">{l3_util:.1f}%</div>
      <div class="kpi-sub">{int(ov_dt.get('l2_with_l3_count') or 0)}/{int(ov_dt.get('l2_total_count') or 0)} L2s delegated</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">verifier_separation_rate</div>
      <div class="kpi-value">{ver_sep:.1f}%</div>
      <div class="kpi-sub">{int(ov_dt.get('verifier_separated_count') or 0)}/{int(ov_dt.get('completed_l2_l3_count') or 0)} verified independently</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">cost_per_verified_slice</div>
      <div class="kpi-value">{esc(cpvs_str)}</div>
      <div class="kpi-sub">Tier cost units: {int(ov_dt.get('total_tier_cost_units') or 0)}</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">backfill_coverage_pct</div>
      <div class="kpi-value">{float(disc.get('backfill_coverage_pct') or 0.0):.1f}%</div>
      <div class="kpi-sub">Telemetry: {float(disc.get('telemetry_coverage_pct') or 0.0):.1f}% ({int(disc.get('transcript_found_count') or 0)}/{int(disc.get('unique_conversations') or 0)} transcripts)</div>
    </div>
  </section>

  <section class="panel">
    <h2>Wave-over-Wave Utilization &amp; Verification</h2>
    {svg_chart}
  </section>

  <section class="panel">
    <h2>Wave-over-Wave Delta</h2>
    <table>
      <thead>
        <tr>
          <th>Transition</th>
          <th class="num">&Delta; L3 Util</th>
          <th class="num">&Delta; Verifier Sep</th>
          <th class="num">&Delta; Cost/Slice</th>
          <th class="num">&Delta; Convs</th>
          <th class="num">&Delta; Max Depth</th>
        </tr>
      </thead>
      <tbody>{delta_rows}</tbody>
    </table>
  </section>

  <section class="grid-2">
    <div class="panel">
      <h2>Per-Level Breakdown</h2>
      <table>
        <thead><tr><th>Level</th><th class="num">Count</th><th class="num">Share</th><th>Distribution</th></tr></thead>
        <tbody>{level_rows}</tbody>
      </table>
    </div>
    <div class="panel">
      <h2>Model-Tier Breakdown</h2>
      <table>
        <thead><tr><th>Tier</th><th class="num">Count</th><th class="num">Share</th><th>Distribution</th></tr></thead>
        <tbody>{tier_rows}</tbody>
      </table>
    </div>
  </section>

  <section class="panel">
    <h2>MAST Failure Buckets</h2>
    {mast_html}
  </section>

  <section class="panel">
    <h2>Parent-CID Integrity Alerts</h2>
    {anomaly_html}
  </section>

  <section class="panel">
    <h2>Top RSI Recommendations</h2>
    {rec_html}
  </section>

  <section class="panel">
    <h2>4-Tier Hierarchy Tree (Interactive)</h2>
    {tree_html}
    <details style="margin-top:12px;">
      <summary class="muted-txt">Show plain ASCII tree</summary>
      <pre class="ascii">{ascii_tree}</pre>
    </details>
  </section>
</div>
</body>
</html>
"""


def _format_compact_summary(report: dict[str, Any]) -> dict[str, Any]:
    disc = report.get("discovery") or {}
    ov = report.get("overall") or {}
    dt = ov.get("depth_telemetry") or {}
    return {
        "ops_dir_name": report.get("ops_dir_name"),
        "generated_utc": report.get("generated_utc"),
        "unique_conversations": disc.get("unique_conversations", 0),
        "completed_done_count": ov.get("completed_done_count", 0),
        "wave_count": len(report.get("waves") or {}),
        "max_tree_depth": dt.get("max_tree_depth", 0),
        "l3_utilization_pct": dt.get("l3_utilization_pct"),
        "verifier_separation_rate": dt.get("verifier_separation_rate"),
        "cost_per_verified_slice": dt.get("cost_per_verified_slice"),
        "backfill_coverage_pct": disc.get("backfill_coverage_pct"),
        "telemetry_coverage_pct": disc.get("telemetry_coverage_pct"),
        "cycles_detected": dt.get("cycles_detected", 0),
        "anomalies_count": len(report.get("parent_cid_anomalies") or []),
        "recommendations_count": len(report.get("recommendations") or []),
        "mast_failure_bucket_count": len(report.get("mast_failure_buckets") or {}),
        "role_overrides_count": len((report.get("recommended_role_overrides") or {}).get("role_overrides") or {}),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Aggregate empirical cross-wave RSI telemetry from Fractalpus ops artifacts."
    )
    parser.add_argument(
        "--ops-dir",
        default="",
        help="Path to the ops runtime directory (defaults to config_loader paths.ops_runtime_dir if configured).",
    )
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="Emit structured JSON report.")
    fmt.add_argument("--markdown", action="store_true", help="Emit Markdown summary report (default).")
    parser.add_argument(
        "--format",
        choices=("text", "json", "md", "html"),
        default=None,
        help="Output format: text, json, md, or html (overrides default when provided).",
    )
    parser.add_argument("--out", default="", help="Optional output file path (written atomically).")
    parser.add_argument(
        "--min-samples",
        type=int,
        default=_DEFAULT_MIN_SAMPLES,
        help="Minimum sample size per role for role_overrides recommendations (default: 3, must be >= 1).",
    )
    parser.add_argument(
        "--brain-dir",
        default="",
        help="Optional Antigravity brain directory containing <cid>/.system_generated/logs/transcript.jsonl.",
    )
    parser.add_argument("--summary", action="store_true", help="Emit compact single-line JSON summary of key RSI metrics (<2KB).")
    parser.add_argument("--self-test", action="store_true", help="Run built-in unit self-test and exit.")
    return parser


def _run_self_test() -> int:
    # 1. Null-vs-0 telemetry extraction.
    r_null = _new_record("c-null")
    _apply_optional_telemetry(r_null, {"steps": 10})
    assert r_null["cost_usd"] is None and r_null["tokens"] is None

    r_zero = _new_record("c-zero")
    _apply_optional_telemetry(r_zero, {"cost_usd": 0.0, "tokens": 0})
    assert r_zero["cost_usd"] == 0.0 and r_zero["tokens"] == 0

    r_io = _new_record("c-io")
    _apply_optional_telemetry(r_io, {"input_tokens": 120, "output_tokens": 80, "cost_usd": 0.05})
    assert r_io["tokens"] == 200 and r_io["cost_usd"] == 0.05

    # 2. Scorecards + confidence + strict null-vs-0.
    sample_records: list[dict[str, Any]] = []
    for i in range(4):
        rec = _new_record(f"res-{i}")
        rec.update({
            "role": "researcher",
            "model": "gemini-helium-medium",
            "status": "completed",
            "launch_utc": f"2026-12-19T0{i}:00:00Z",
            "completed_utc": f"2026-12-19T0{i}:02:00Z",
            "steps": 20,
            "compactions": 0.0,
        })
        sample_records.append(rec)
    low_rec = _new_record("arc-0")
    low_rec.update({"role": "architect", "model": "gemini-4-neon-medium", "status": "completed"})
    sample_records.append(low_rec)

    scs = build_role_scorecards(sample_records, min_samples=3)
    assert scs["researcher"]["success_rate"] == 1.0
    assert scs["researcher"]["cost_usd"] == {"recorded": 0, "total": None, "mean": None}
    assert scs["researcher"]["tokens"] == {"recorded": 0, "total": None, "mean": None}
    assert scs["researcher"]["confidence"] == "medium"
    assert scs["researcher"]["recommended_tier"] == "worker"
    assert scs["architect"]["confidence"] == "low"

    # 3. Recommendation + banned-model enforcement.
    ro = recommend_role_overrides(scs, min_samples=3)
    assert ro["role_overrides"] == {"researcher": "worker"}
    assert ro["skipped_low_confidence"] == ["architect"]

    banned_card = {
        "builder": {
            "role": "builder",
            "sample_size": 5,
            "terminal_count": 5,
            "success_rate": 1.0,
            "recommended_tier": "gemini-4-carbon-high",
        },
        "verifier": {
            "role": "verifier",
            "sample_size": 5,
            "terminal_count": 5,
            "success_rate": 1.0,
            "recommended_tier": "worker",
        },
    }
    ro_ban = recommend_role_overrides(
        banned_card,
        min_samples=3,
        cfg={"models": {"worker": "gemini-4-neon-high"}},
    )
    assert ro_ban["role_overrides"] == {}, ro_ban

    # 4. L3 normalization, tier classification & cycle-safe depth walk.
    assert _norm_level("l3") == "L3"
    assert _classify_model_tier("l3") == "l3"
    assert _classify_model_tier("l3_subagent") == "l3_subagent"
    assert _classify_model_tier("gemini-helium-medium", level="L3") == "l3"
    assert _classify_model_tier("gemini-helium-medium") == "worker"
    cyc_nodes = {
        "a": {**_new_record("a"), "level": "L1", "parent_conversation_id": "b"},
        "b": {**_new_record("b"), "level": "L2", "parent_conversation_id": "a"},
    }
    cyc_depths, cyc_count = _compute_tree_depths(cyc_nodes)
    assert cyc_count >= 1 and isinstance(cyc_depths["a"], int) and isinstance(cyc_depths["b"], int)

    # 5. --min-samples validation rejects < 1 with exit 2.
    assert main(["--min-samples", "0"]) == 2
    print("PASS: rsi_metrics self-test verified (null-vs-0 cost/tokens, scorecards, role_overrides, banned-model guard, L3 depth/cycles, --min-samples).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.self_test:
        return _run_self_test()
    if args.min_samples < 1:
        print(f"Error: --min-samples must be >= 1, got {args.min_samples}", file=sys.stderr)
        return 2

    ops_raw = str(args.ops_dir or "").strip()
    ops_dir = Path(ops_raw) if ops_raw else _resolve_default_ops_dir()
    if ops_dir is None:
        print("Error: --ops-dir is required (no ops_runtime_dir resolved from config).", file=sys.stderr)
        return 2
    if not ops_dir.exists() or not ops_dir.is_dir():
        print(f"Error: --ops-dir does not exist or is not a directory: {ops_dir}", file=sys.stderr)
        return 2

    brain_raw = str(args.brain_dir or "").strip()
    brain_dir = Path(brain_raw) if brain_raw else None
    report = build_report(ops_dir, min_samples=args.min_samples, brain_dir=brain_dir)
    chosen_fmt = args.format
    if chosen_fmt is None:
        chosen_fmt = "json" if args.json else "md"
    else:
        if args.json and chosen_fmt != "json":
            print(f"Error: conflicting flags --json and --format {chosen_fmt}", file=sys.stderr)
            return 2
        if args.markdown and chosen_fmt != "md":
            print(f"Error: conflicting flags --markdown and --format {chosen_fmt}", file=sys.stderr)
            return 2

    if args.summary:
        format_summary = _load_sibling_module("summary_emitter").format_summary
        output = format_summary(_format_compact_summary(report)) + "\n"
    elif chosen_fmt == "json":
        output = json.dumps(report, indent=2) + "\n"
    elif chosen_fmt == "html":
        output = render_html(report)
    elif chosen_fmt == "text":
        output = render_text(report)
    else:
        output = render_markdown(report)

    out_path = str(args.out or "").strip()
    if out_path:
        _atomic_write_text(Path(out_path), output)
    else:
        sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
