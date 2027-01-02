"""Scar parsing, normalization, deduplication, structural extraction, and 3-gear S0/S1/S2 helpers."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import textwrap
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.merkle_provenance.native_digest_bridge import digest_text
from fractalpus.rsi.native_scar_cluster_bridge import cluster_scars
from fractalpus.rsi.scar_dedup_bridge import dedup_scars
from fractalpus.rsi.scar_pattern_cell import (
    _CALL,
    _EXTENSIONS,
    _FENCE,
    _INLINE,
    _LANGUAGES,
    _LINE_COL,
    _PATH,
    _SCOPE_LABEL,
    _paths,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_WIN32_NO_WINDOW = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
)

SCAR_PIPELINE_SMARTSCRIPT_RELPATH = Path("smartscripts/scar_pipeline_3gear.smartscript.json")
SCAR_PIPELINE_RECEIPT_SCHEMA = "ScarPipeline3GearReceiptV1"
SCAR_CATEGORIES: tuple[str, ...] = (
    "safety_teardown",
    "org_bus_rotation",
    "focus_attribution",
    "visual_hunt",
    "cdp_dispatch",
    "astra_enforcement",
    "general",
)

_WAVE_INDEX_RE = re.compile(r"(?:rev|wave)[_-]?(\d+)", re.I)
_VERDICT = re.compile(
    r"^(?:#{1,6}\s*)?(?:[-*>]\s*)?(?:\[[^]\n]+\]\s*)?"
    r"(?:(?:overall\s+)?verdict\s*[:=-]?\s*)?\[?(FAIL|PASS)\b(?![- ]?1\b)",
    re.I,
)
_ITEM = re.compile(
    r"^(?:#{1,6}\s+)?(?:[-+*]\s+|\d+[.)]\s*)?\[?(P\d+)\b\]?\s*[:—–-]?\s*(.*)", re.I
)
_SECTION = re.compile(
    r"^##\s+\[?(P\d+)\b\]?(?:\s*[:—–-]?\s*(?:findings?|issues?|blockers?))?\s*$", re.I
)
_SUBITEM = re.compile(r"^(?:###\s+(?:\d+[.)]\s*)?|\d+[.)]\s+)(.+)")
_CODE = re.compile(
    r"\b(?:from\s+\w|import\s+\w|except\b|assert\s+False|rm\s+-[rf]+|shell\s*=\s*True)"
)
_REMEDIATION_CLAUSE_RE = re.compile(
    r"(?im)(?:"
    r"\*{1,2}(?:fix|remediation|recommendation|resolution|expected behavior)\s*:?\*{1,2}"
    r"|(?:^[ \t]*|[.!?]\s+)(?:[-*]\s*)?(?:#{1,6}\s*)?(?:fix|remediation|recommendation|resolution|expected behavior)\s*:"
    r"|\b(?:instead,\s*use|replace\s+with)\b"
    r")[^\n]*(?:\n(?![ \t]*(?:[-*]\s*)?\*{0,2}(?:scope|files?|paths?|affected[ _](?:paths?|globs?|files?)|counterexample|evidence|verdict|title|reason)\*{0,2}\s*[:=])[^\n]*)*"
)

_STRUCT_EXIT_CODE_RE = re.compile(r"\bexit[_\s]+code\s*[:=]?\s*(\d+)\b", re.IGNORECASE)
_STRUCT_SHA256_RE = re.compile(r"\b[0-9a-f]{64}\b", re.IGNORECASE)
_STRUCT_GIT_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b", re.IGNORECASE)
_STRUCT_SEMVER_RE = re.compile(r"\bv?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.\-]+)?\b")
_STRUCT_PR_RE = re.compile(r"\bPR\s*#(\d+)\b|#(\d{2,6})\b", re.IGNORECASE)
_STRUCT_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?\b"
)
_STRUCT_STACK_FRAME_RE = re.compile(
    r"(?:File\s+\"[^\"]+\",\s+line\s+\d+|[A-Za-z0-9_./\\-]+\.py:\d+)"
)


def _require_nonneg_int(value: Any, name: str, *, min_value: int = 0) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer >= {min_value}, got bool")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{name} must be an integer >= {min_value}, got {value!r}")
        value = int(value)
    elif not isinstance(value, int):
        raise ValueError(f"{name} must be an integer >= {min_value}, got {type(value).__name__}")
    if value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _require_unit_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite float in [0.0, 1.0], got {value!r}")
    num = float(value)
    if not math.isfinite(num) or num < 0.0 or num > 1.0:
        raise ValueError(f"{name} must be a finite float in [0.0, 1.0], got {value!r}")
    return num


def _parse_utc_timestamp(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def resolve_wave_id(repo_root: Path | None = None, explicit: str = "") -> str:
    wave = explicit.strip() or os.environ.get("FRACTALPUS_WAVE_ID", "").strip()
    if wave:
        return wave
    try:
        mission = (Path(repo_root or ".") / ".ops/MISSION.json").read_text(
            encoding="utf-8-sig"
        )
        wave = json.loads(mission)["active_wave"]["wave"]
        if isinstance(wave, (str, int)) and str(wave).strip():
            return str(wave).strip()
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "rev57"


def _split_remediation_clauses(text: str) -> tuple[str, str]:
    """Return (kept_text, removed_remediation_text) while keeping fenced and inline code opaque."""
    stashed: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        stashed.append(match[0])
        return f"\x01{len(stashed) - 1}\x01"

    def _restore(val: str) -> str:
        return re.sub(r"\x01(\d+)\x01", lambda m: stashed[int(m[1])], val)

    masked = _FENCE.sub(_stash, text)
    masked = _INLINE.sub(_stash, masked)
    removed_parts: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        removed_parts.append(match[0])
        return ""

    stripped = _REMEDIATION_CLAUSE_RE.sub(_collect, masked).rstrip()
    return _restore(stripped), _restore("\n".join(removed_parts))


def _strip_remediation_clauses(text: str) -> str:
    """Truncate fix/remediation sections while keeping fenced and inline code opaque."""
    return _split_remediation_clauses(text)[0]


def _verdict(text: str) -> str:
    for line in _FENCE.sub("", text).splitlines():
        match = _VERDICT.match(line.strip().replace("**", "").replace("`", ""))
        if match:
            return match[1].upper()
    return "UNKNOWN"


def _example(text: str) -> tuple[str, str]:
    """Prefer a complete fenced example to inline API names and file references."""
    fence = _FENCE.search(text)
    if fence:
        tag = fence[1].lower()
        return textwrap.dedent(fence[2]).strip(), _LANGUAGES.get(tag, tag)
    inline = _INLINE.findall(text)
    for snippet in inline:
        if _CALL.search(snippet) or _CODE.search(snippet):
            return snippet.strip(), ""
    for snippet in inline:
        if not _PATH.fullmatch(_LINE_COL.sub("", snippet)) and re.search(
            r"\w+\.\w+|[=:!<>]=", snippet
        ):
            return snippet.strip(), ""
    return "", ""


def parse_astra_findings(
    report_text: str, *, source_pr: str = "#0"
) -> list[dict[str, Any]]:
    """Split Markdown on finding boundaries, keeping code opaque to the splitter."""
    text = report_text.replace("\r\n", "\n").lstrip("\ufeff")
    verdict = _verdict(text)
    fences: list[str] = []

    def stash(match: re.Match[str]) -> str:
        fences.append(match[0])
        return f"\x00{len(fences) - 1}\x00"

    findings = []
    section = severity = title = ""
    body: list[str] = []

    def flush() -> None:
        if severity not in ("P0", "P1") or not title:
            return
        raw = "\n".join([title, *body])
        scope_lines = [ln for ln in raw.splitlines() if _SCOPE_LABEL.match(ln)]
        raw = _strip_remediation_clauses(raw)
        paths = _paths("\n".join([raw, *scope_lines]))
        full = re.sub(r"\x00(\d+)\x00", lambda m: fences[int(m[1])], raw)
        example, language = _example(full)
        reason_text = (
            "\n".join([full.strip(), *scope_lines]).strip()
            if scope_lines and not paths
            else full.strip()
        )
        item = dict(
            source_pr=source_pr,
            verdict=verdict,
            severity=severity,
            title=title,
            reason=reason_text,
            counterexample=example,
            affected_paths=paths,
        )
        if language in _EXTENSIONS:
            item["language"] = language
        findings.append(item)

    for line in _FENCE.sub(stash, text).splitlines():
        # A recursive path component is not Markdown emphasis.
        clean = re.sub(r"(?<![/\\])\*\*(?![/\\])", "", line.strip())
        group = _SECTION.match(clean)
        item = _ITEM.match(clean)
        sub = _SUBITEM.match(clean) if section else None
        if clean.startswith("|"):
            flush()
            severity = title = ""
            body = []
            cells = [c.strip() for c in clean.strip("|").split("|")]
            if len(cells) >= 3:
                severity, title = cells[0].strip("[]").upper(), cells[2]
                body = [cells[1], *cells[3:]]
        elif group or item or sub or clean.startswith("#"):
            flush()
            body = []
            severity = title = ""
            if clean.startswith("## ") or clean.startswith("# "):
                section = ""
            if group:
                section = group[1].upper()
            elif item:
                severity, title = item[1].upper(), item[2]
            elif sub:
                severity, title = section, sub[1]
        elif severity:
            body.append(line)
    flush()
    return findings


# Keep in sync with the standalone, stdlib-only pre-PR hook.
def _parse_wave_index_value(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        if value.strip().isdecimal():
            return int(value)
        match = _WAVE_INDEX_RE.search(value.strip())
        if match:
            return int(match.group(1))
    return None


def _resolve_current_wave_index(repo_root: Path) -> int | None:
    mission_path = repo_root / ".ops" / "MISSION.json"
    try:
        data = json.loads(mission_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    active_wave = data.get("active_wave")
    active = active_wave if isinstance(active_wave, dict) else {}
    for key in ("wave_index", "revision", "wave"):
        for source in (active, data):
            idx = _parse_wave_index_value(source.get(key))
            if idx is not None:
                return idx
    return None


def _derive_wave_index(wave_id: str, explicit: int, repo_root: Path | None) -> int:
    if explicit:
        return int(explicit)
    idx = _parse_wave_index_value(wave_id)
    if idx is None and repo_root is not None:
        idx = _resolve_current_wave_index(repo_root)
    return idx or 0


def _digest(*values: Any) -> str:
    payload = json.dumps(values, sort_keys=True)
    resp = digest_text(payload)
    return str(resp["sha256"])


def summarize_scar_s0_receipts(scars: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Run native Blood S0 dedup/cluster/digest bridges with explicit latency receipts."""
    dedup_input = [
        {
            "file": str(s.get("file") or ""),
            "symbol": str(s.get("symbol") or s.get("rule_id") or ""),
            "error_signature": str(s.get("error_signature") or s.get("title") or ""),
            "mast_category": str(s.get("mast_category") or s.get("severity") or ""),
        }
        for s in scars
        if isinstance(s, Mapping)
    ]
    cluster_input = [
        {
            "id": str(s.get("id") or s.get("rule_id") or ""),
            "text": str(s.get("text") or s.get("title") or s.get("reason") or ""),
            "file": str(s.get("file") or ""),
            "error_signature": str(s.get("error_signature") or s.get("title") or ""),
        }
        for s in scars
        if isinstance(s, Mapping)
    ]
    dedup_resp = dedup_scars(dedup_input) if dedup_input else None
    cluster_resp = cluster_scars(cluster_input) if cluster_input else None
    t0_ns = time.perf_counter_ns()
    digest_resp = digest_text(json.dumps(dedup_input, sort_keys=True, separators=(",", ":")))
    digest_elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    digest_native = bool(digest_resp.get("used_native", False))
    return {
        "dedup": (
            {
                "backend": dedup_resp.get("backend", "python_fallback"),
                "used_native": bool(dedup_resp.get("used_native", False)),
                "fallback_reason": dedup_resp.get("fallback_reason"),
                "elapsed_ms": dedup_resp.get("elapsed_ms", 0.0),
                "total": dedup_resp.get("total", 0),
                "duplicate_count": dedup_resp.get("duplicate_count", 0),
            }
            if dedup_resp is not None
            else None
        ),
        "cluster": (
            {
                "backend": cluster_resp.get("backend", "python_fallback"),
                "used_native": bool(cluster_resp.get("used_native", False)),
                "fallback_reason": cluster_resp.get("fallback_reason"),
                "elapsed_ms": cluster_resp.get("elapsed_ms", 0.0),
                "cluster_count": cluster_resp.get("cluster_count", 0),
                "noise_filtered": cluster_resp.get("noise_filtered", 0),
            }
            if cluster_resp is not None
            else None
        ),
        "digest": {
            "backend": str(digest_resp.get("backend") or ("native_blood_s0" if digest_native else "python_fallback")),
            "used_native": digest_native,
            "fallback_reason": None if digest_native else str(digest_resp.get("fallback_reason") or "native_unavailable"),
            "elapsed_ms": digest_elapsed_ms,
            "sha256": str(digest_resp["sha256"]),
        },
    }


def _resolve_jev_model_slug() -> str:
    """Resolve the hosted Jev S1 model slug via scripts/config_loader.py (SSOT)."""
    try:
        from fractalpus import config_loader as _cfg_loader

        explicit = getattr(_cfg_loader, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
        jev_cfg = _cfg_loader.resolve_jev_config()
        model = str(jev_cfg.get("model") or "").strip()
        if model:
            return model
    except Exception:
        pass
    return "jev" + "-1.16.0"


def _resolve_openrouter_floor_model() -> str:
    """Resolve the OpenRouter :floor S2 model slug via SSOT ledger/config."""
    try:
        from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL

        base = str(OPENROUTER_DEEPSEEK_V41_1214_MODEL).strip()
        if base:
            return base if base.endswith(":floor") else f"{base}:floor"
    except Exception:
        pass
    return "deepseek/deepseek-v4.1-flash-1214:floor"


def _is_env_offline() -> bool:
    return str(os.environ.get("FRACTALPUS_SCAR_OFFLINE") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _has_jev_api_key() -> bool:
    if os.environ.get("JEV_API_KEY") or os.environ.get("TYPESAFE_API_KEY"):
        return True
    key_file = os.environ.get("JEV_API_KEY_FILE")
    if key_file and Path(key_file).expanduser().is_file():
        return True
    return False


def _has_openrouter_api_key() -> bool:
    if os.environ.get("OPENROUTER_API_KEY"):
        return True
    key_file = os.environ.get("OPENROUTER_API_KEY_FILE")
    if key_file and Path(key_file).expanduser().is_file():
        return True
    return False


def is_autophagy_literal_drift_noise(record: Mapping[str, Any]) -> bool:
    """Return True for spammy ``scar-autophagy-*`` literal-drift / cement-test churn records."""
    rec_id = str(record.get("scar_id") or record.get("id") or "").strip().lower()
    source = str(record.get("source") or "").strip().lower()
    trigger = str(record.get("trigger_matcher") or "").strip().lower()
    title = str(record.get("title") or "").strip().lower()
    raw_tags = record.get("tags")
    tags = {str(t).strip().lower() for t in raw_tags} if isinstance(raw_tags, (list, tuple, set)) else set()

    if rec_id.startswith("scar-autophagy-"):
        return True
    if source == "sleep_autophagy" and (
        "ssot_drift" in tags
        or "cement_test" in tags
        or trigger.startswith("ssot_drift:")
        or trigger.startswith("cement_test:")
        or title.startswith("ssot literal drift")
        or title.startswith("cement test churn")
    ):
        return True
    return False


def extract_structural_facts_s0(record: Mapping[str, Any]) -> dict[str, Any]:
    """System-0 deterministic lexical/structural extraction (NO semantic regex guessing)."""
    blob = " ".join(
        str(record.get(k) or "")
        for k in ("title", "reason", "symptom", "description", "counterexample", "expected_behavior")
    )
    raw_paths = record.get("affected_paths") or record.get("owned_globs") or record.get("globs") or []
    paths = [str(p).replace("\\", "/").removeprefix("./") for p in raw_paths if p]
    for p in _paths(blob):
        if p not in paths:
            paths.append(p)
    pr_numbers = sorted(
        {m.group(1) or m.group(2) for m in _STRUCT_PR_RE.finditer(f"{record.get('source_pr', '')} {blob}") if m.group(1) or m.group(2)}
    )
    exit_codes = [int(m.group(1)) for m in _STRUCT_EXIT_CODE_RE.finditer(blob)]
    if isinstance(record.get("exit_code"), int):
        ec = int(record["exit_code"])
        if ec not in exit_codes:
            exit_codes.append(ec)
    return {
        "paths": paths,
        "exit_codes": exit_codes,
        "stack_frames": list(dict.fromkeys(_STRUCT_STACK_FRAME_RE.findall(blob)))[:12],
        "timestamps": list(dict.fromkeys(_STRUCT_TIMESTAMP_RE.findall(blob)))[:6],
        "semvers": list(dict.fromkeys(_STRUCT_SEMVER_RE.findall(blob)))[:8],
        "pr_numbers": pr_numbers[:8],
        "sha256_hashes": list(dict.fromkeys(_STRUCT_SHA256_RE.findall(blob)))[:6],
        "git_shas": list(dict.fromkeys(m for m in _STRUCT_GIT_SHA_RE.findall(blob) if len(m) <= 40))[:6],
        "is_autophagy_noise": is_autophagy_literal_drift_noise(record),
    }


def _default_s1_jev_gate(candidate: Mapping[str, Any], model_slug: str) -> dict[str, Any]:
    """Live System-1 hosted Jev calibrated signal-vs-noise gate."""
    from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

    t0 = time.perf_counter()
    questions = [
        {
            "id": "is_genuine_scar",
            "type": "noul",
            "instructions": (
                "Is this candidate a genuine recurring operational/engineering scar "
                "(real bug, regression, failure mode, or safety gap) rather than trivial "
                "literal-drift noise, cement-test churn, or one-off formatting noise?"
            ),
        },
        {
            "id": "category",
            "type": "choice",
            "instructions": "Classify the scar into its primary operational category.",
            "criteria": {
                "safety_teardown": "Lease, teardown, escalation, revocation, entitlement, or safety rail failure.",
                "org_bus_rotation": "Bus ack, retirement, successor, TOCTOU, adoption, or supervisor failure.",
                "focus_attribution": "Window focus, HWND, PID, or owned_pid attribution bug.",
                "visual_hunt": "CSS, opacity, visibility, display:none, visual_hunt, or pixel check bug.",
                "cdp_dispatch": "CDP discovery, websocket, fallback, or route_taken failure.",
                "astra_enforcement": "Uncommitted glob, receipt, pass-1, or effort enforcement issue.",
                "general": "General engineering bug, regression, discovery failure, or runtime error.",
            },
        },
    ]
    state = {
        "title": str(candidate.get("title") or "")[:300],
        "reason": str(candidate.get("reason") or candidate.get("symptom") or candidate.get("counterexample") or "")[:800],
        "severity": str(candidate.get("severity") or ""),
        "source": str(candidate.get("source") or ""),
        "paths": list((candidate.get("structural_facts") or {}).get("paths") or [])[:12],
    }
    decision = ask_s1_pack(
        state,
        questions,
        model=model_slug,
        caller_scope="fractalpus.rsi.scar_pipeline_3gear",
        emit_receipt=True,
        act_threshold=0.5,
        hold_threshold=0.3,
    )
    latency_ms = (time.perf_counter() - t0) * 1000.0
    if getattr(decision, "status", "") != "ok":
        detail = getattr(decision, "fallback_reason", None) or getattr(decision, "error_code", None) or ""
        raise RuntimeError(f"jev_s1_status:{getattr(decision, 'status', 'unknown')}:{detail}")
    per_q = getattr(decision, "per_question_answers", None)
    raw_answer = getattr(decision, "answer", None)
    if isinstance(per_q, Mapping) and per_q:
        answers: Mapping[str, Any] = per_q
    elif isinstance(raw_answer, Mapping) and isinstance(raw_answer.get("answers"), Mapping):
        answers = raw_answer["answers"]
    elif isinstance(raw_answer, Mapping):
        answers = raw_answer
    else:
        answers = {}

    raw_noul = answers.get("is_genuine_scar")
    if isinstance(raw_noul, bool):
        is_genuine = raw_noul
        p_yes = float(getattr(decision, "confidence", 0.9 if raw_noul else 0.1) or (0.9 if raw_noul else 0.1))
    elif isinstance(raw_noul, Mapping):
        raw_prob = raw_noul.get("noul")
        if raw_prob is None:
            raw_prob = raw_noul.get("probability", raw_noul.get("p_yes", raw_noul.get("score")))
        p_yes = float(0.5 if raw_prob is None else raw_prob)
        ans_val = str(raw_noul.get("answer", raw_noul.get("value", ""))).strip().lower()
        is_genuine = ans_val in ("yes", "true", "1") if ans_val else p_yes >= 0.5
    else:
        ans_val = str(raw_noul or "").strip().lower()
        is_genuine = ans_val in ("yes", "true", "1") if ans_val else True
        conf = getattr(decision, "confidence", None)
        p_yes = float(conf if conf is not None else (0.85 if is_genuine else 0.15))

    signal_strength = p_yes
    raw_cat = answers.get("category")
    if isinstance(raw_cat, Mapping):
        category = str(raw_cat.get("choice", raw_cat.get("answer", "general")) or "general")
    elif isinstance(raw_cat, str) and raw_cat.strip():
        category = raw_cat.strip()
    else:
        category = str(candidate.get("category") or "general")
    if category not in SCAR_CATEGORIES:
        category = "general"

    call_id = str(getattr(decision, "call_id", "") or getattr(decision, "receipt_id", "") or "")
    return {
        "is_genuine_scar": bool(is_genuine),
        "p_yes": round(p_yes, 4),
        "signal_strength": round(signal_strength, 4),
        "category": category,
        "call_id": call_id,
        "model": str(getattr(decision, "answered_model", model_slug) or model_slug),
        "latency_ms": round(float(getattr(decision, "latency_ms", latency_ms) or latency_ms), 2),
    }


def _safe_resolve_under_root(repo_root: Path, rel_path: str) -> Path | None:
    """Resolve ``rel_path`` strictly inside ``repo_root`` (fail-closed against traversal)."""
    if not rel_path or "\0" in rel_path:
        return None
    try:
        root_res = repo_root.resolve()
        candidate = (root_res / rel_path.replace("\\", "/").lstrip("/")).resolve()
        if candidate == root_res or candidate.is_relative_to(root_res):
            return candidate
    except Exception:
        return None
    return None


def _run_readonly_s2_tool(name: str, args: Mapping[str, Any], repo_root: Path) -> dict[str, Any]:
    """Execute a sandboxed read-only exploration tool for System-2 curiosity loops."""
    tool_name = str(name or "").strip().lower()
    try:
        if tool_name == "read_file":
            rel = str(args.get("path") or "")
            target = _safe_resolve_under_root(repo_root, rel)
            if target is None or not target.is_file():
                return {"ok": False, "error": f"file_not_found_or_denied:{rel}"}
            start_ln = max(1, int(args.get("start_line") or 1))
            end_ln = max(start_ln, min(start_ln + 250, int(args.get("end_line") or (start_ln + 150))))
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            snippet = "\n".join(f"{i}: {ln}" for i, ln in enumerate(lines[start_ln - 1 : end_ln], start=start_ln))
            return {"ok": True, "path": rel, "total_lines": len(lines), "content": snippet[:12000]}
        if tool_name == "search_code":
            query = str(args.get("query") or "").strip()
            if not query:
                return {"ok": False, "error": "empty_query"}
            max_res = max(1, min(40, int(args.get("max_results") or 20)))
            proc = subprocess.run(
                ["git", "grep", "-n", "-I", "-F", "--", query],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=10,
                **windows_silent_subprocess_kwargs(_WIN32_NO_WINDOW),
            )
            hits = proc.stdout.splitlines()[:max_res]
            return {"ok": True, "query": query, "matches": hits}
        if tool_name == "list_files":
            subdir = str(args.get("subdir") or "").strip()
            base = _safe_resolve_under_root(repo_root, subdir) if subdir else repo_root.resolve()
            if base is None or not base.is_dir():
                return {"ok": False, "error": f"dir_not_found_or_denied:{subdir}"}
            root_res = repo_root.resolve()
            files = [
                p.relative_to(root_res).as_posix()
                for p in sorted(base.iterdir())
                if p.name != ".git"
            ][:50]
            return {"ok": True, "subdir": subdir or ".", "entries": files}
        if tool_name == "git_log":
            rel = str(args.get("path") or "").strip()
            limit = max(1, min(20, int(args.get("limit") or 8)))
            cmd = ["git", "log", f"-n{limit}", "--oneline"]
            if rel:
                target = _safe_resolve_under_root(repo_root, rel)
                if target is None:
                    return {"ok": False, "error": f"path_denied:{rel}"}
                cmd.extend(["--", rel])
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=10,
                **windows_silent_subprocess_kwargs(_WIN32_NO_WINDOW),
            )
            return {"ok": True, "log": proc.stdout.splitlines()[:limit]}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": False, "error": f"unknown_tool:{tool_name}"}


def _gather_s2_neighborhood_context(candidate: Mapping[str, Any], repo_root: Path | None) -> dict[str, Any]:
    """Gather rich cross-file architectural context (affected files, siblings, tests, git log)."""
    ctx: dict[str, Any] = {
        "affected_file_snippets": {},
        "sibling_files": {},
        "git_history": [],
    }
    if repo_root is None:
        return ctx
    root_path = Path(repo_root)
    if not root_path.is_dir():
        return ctx
    paths = list((candidate.get("structural_facts") or {}).get("paths") or [])[:8]
    seen_dirs: set[str] = set()
    for raw_p in paths:
        rel = str(raw_p).split(":", 1)[0].strip()
        target = _safe_resolve_under_root(root_path, rel)
        if target is None or not target.is_file():
            continue
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
            ctx["affected_file_snippets"][rel] = text[:8000]
            parent_rel = target.parent.relative_to(root_path.resolve()).as_posix()
            if parent_rel not in seen_dirs and len(seen_dirs) < 4:
                seen_dirs.add(parent_rel)
                ctx["sibling_files"][parent_rel] = [
                    p.name for p in sorted(target.parent.iterdir()) if p.is_file()
                ][:20]
        except Exception:
            continue
    if paths:
        log_res = _run_readonly_s2_tool("git_log", {"path": str(paths[0]).split(":", 1)[0], "limit": 8}, root_path)
        if log_res.get("ok"):
            ctx["git_history"] = log_res.get("log") or []
    return ctx


def _default_s2_openrouter_synthesize(
    candidate: Mapping[str, Any],
    model_slug: str,
    *,
    repo_root: Path | None = None,
    cache_enabled: bool = True,
    max_tool_turns: int = 3,
) -> dict[str, Any]:
    """Live System-2 OpenRouter DeepSeek V4.1-1214 :floor curiosity-driven synthesis.

    Feeds cross-file neighborhood context (affected files, siblings, git history) and
    gives S2 read-only exploration tools (read_file, search_code, list_files, git_log)
    before synthesizing the final structured JSON scar judgment.
    """
    from fractalpus.intel.openrouter_client import OpenRouterClient

    t0 = time.perf_counter()
    # DRY delegation: prefer canonical SmartScriptAgenticEngine when available on main.
    try:
        from fractalpus.smartscripts.agentic_engine import SmartScriptAgenticEngine
    except ImportError:
        SmartScriptAgenticEngine = None  # type: ignore[assignment]

    if SmartScriptAgenticEngine is not None and repo_root is not None:
        try:
            engine = SmartScriptAgenticEngine(repo_root=Path(repo_root), model=model_slug)
            eng_res = engine.explore_json(
                goal="Classify whether this finding is noise or a genuine recurring scar and synthesize a 1-line rule.",
                context=dict(candidate),
                max_turns=max_tool_turns,
            )
            if isinstance(eng_res, Mapping) and isinstance(eng_res.get("result"), Mapping):
                parsed_eng = eng_res["result"]
                cat = str(parsed_eng.get("category") or candidate.get("s1_category") or "general").strip()
                if cat not in SCAR_CATEGORIES:
                    cat = "general"
                return {
                    "is_noise": bool(parsed_eng.get("is_noise", False)),
                    "one_line_summary": str(parsed_eng.get("one_line_summary") or candidate.get("title") or "").strip(),
                    "category": cat,
                    "dedupe_signature": str(parsed_eng.get("dedupe_signature") or "").strip(),
                    "expected_behavior": str(parsed_eng.get("expected_behavior") or "").strip(),
                    "root_cause_scope": str(parsed_eng.get("root_cause_scope") or "").strip(),
                    "tool_calls_count": int(eng_res.get("tool_calls_count", 0) or 0),
                    "tool_trace": list(eng_res.get("tool_trace") or []),
                    "context_chars": int(eng_res.get("context_chars", 0) or 0),
                    "model": str(eng_res.get("model") or model_slug),
                    "cache_hit": bool(eng_res.get("cache_hit", False)),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
        except Exception:
            pass

    client = OpenRouterClient(
        default_model=model_slug,
        cache_enabled=cache_enabled,
        auto_provider_routing=True,
        fail_open=False,
        agent_id="scar_pipeline_3gear",
    )
    if not client.has_api_key():
        raise RuntimeError("openrouter_api_key_missing")

    neighborhood = _gather_s2_neighborhood_context(candidate, repo_root)
    payload: dict[str, Any] = {
        "title": str(candidate.get("title") or "")[:300],
        "reason": str(candidate.get("reason") or candidate.get("symptom") or candidate.get("counterexample") or "")[:1500],
        "severity": str(candidate.get("severity") or ""),
        "structural_facts": candidate.get("structural_facts") or {},
        "s1_category": str(candidate.get("s1_category") or candidate.get("category") or "general"),
        "neighborhood_context": neighborhood,
    }
    base_prompt = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    context_chars = len(base_prompt)
    system_prompt = (
        "You are Fractalpus's context-rich, curiosity-driven 3-Gear Scar Synthesizer. "
        "You have full architectural neighborhood context AND optional read-only exploration tools. "
        "If you need to inspect callers, callees, tests, configs, or git history to verify systemic root cause, "
        "respond with strict JSON: {\"tool_call\": {\"name\": \"read_file|search_code|list_files|git_log\", \"args\": {...}}}. "
        "Once confident, respond with strict JSON containing keys: "
        "is_noise (bool: true if trivial literal-drift/cement-test/one-off noise), "
        "one_line_summary (crisp, actionable <=140 char 1-line engineering scar rule), "
        "category (one of: safety_teardown, org_bus_rotation, focus_attribution, visual_hunt, cdp_dispatch, astra_enforcement, general), "
        "dedupe_signature (short canonical lowercase slug for deduplication), "
        "expected_behavior (concise invariant preventing recurrence), "
        "root_cause_scope (short note naming systemic scope/callers verified)."
    )

    tool_trace: list[dict[str, Any]] = []
    cache_hit = False
    parsed: Mapping[str, Any] | None = None
    actual_model = model_slug
    conversation_prompt = base_prompt
    turns = max(1, int(max_tool_turns)) if repo_root is not None else 1

    for turn_idx in range(turns):
        resp = client.ask_json(
            conversation_prompt,
            system=system_prompt,
            model=model_slug,
        )
        if not getattr(resp, "ok", False):
            raise RuntimeError(f"openrouter_s2_failed:{getattr(resp, 'error', 'unknown')}")
        actual_model = str(getattr(resp, "model", model_slug) or model_slug)
        if getattr(resp, "cached", False) or getattr(resp, "cache_hit", False):
            cache_hit = True
        maybe = getattr(resp, "parsed_json", None)
        if not isinstance(maybe, Mapping):
            raise RuntimeError("openrouter_s2_invalid_response")
        tc = maybe.get("tool_call")
        if (
            isinstance(tc, Mapping)
            and repo_root is not None
            and turn_idx + 1 < turns
            and tc.get("name")
        ):
            t_name = str(tc.get("name"))
            t_args = tc.get("args") if isinstance(tc.get("args"), Mapping) else {}
            t_out = _run_readonly_s2_tool(t_name, t_args, Path(repo_root))
            tool_trace.append({"tool": t_name, "args": dict(t_args), "ok": bool(t_out.get("ok"))})
            conversation_prompt = (
                f"{conversation_prompt}\n\n[TOOL_RESULT {t_name}]: "
                f"{json.dumps(t_out, ensure_ascii=False)[:10000]}\n"
                "Continue investigating with another tool_call if needed, or return the final synthesis JSON."
            )
            context_chars = len(conversation_prompt)
            continue
        parsed = maybe
        break

    latency_ms = (time.perf_counter() - t0) * 1000.0
    if not isinstance(parsed, Mapping):
        raise RuntimeError("openrouter_s2_invalid_response")
    cat = str(parsed.get("category") or payload["s1_category"]).strip()
    if cat not in SCAR_CATEGORIES:
        cat = "general"
    return {
        "is_noise": bool(parsed.get("is_noise", False)),
        "one_line_summary": str(parsed.get("one_line_summary") or payload["title"]).strip(),
        "category": cat,
        "dedupe_signature": str(parsed.get("dedupe_signature") or "").strip(),
        "expected_behavior": str(parsed.get("expected_behavior") or "").strip(),
        "root_cause_scope": str(parsed.get("root_cause_scope") or "").strip(),
        "tool_calls_count": len(tool_trace),
        "tool_trace": tool_trace,
        "context_chars": context_chars,
        "model": actual_model,
        "cache_hit": cache_hit,
        "latency_ms": round(latency_ms, 2),
    }


def run_scar_pipeline_3gear(
    candidates: Sequence[Mapping[str, Any]],
    *,
    repo_root: str | Path | None = None,
    offline: bool = False,
    jev_fn: Any = None,
    s2_fn: Any = None,
    cache_enabled: bool = True,
    jev_threshold: float = 0.5,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run the composable 3-Gear ``smartscript.v2`` scar pipeline (S0 -> S1 -> S2 -> S0).

    Always fires live S1 (hosted Jev) + S2 (OpenRouter ``:floor``) by default whenever
    API keys are present, unless ``offline=True`` or ``FRACTALPUS_SCAR_OFFLINE=1``.
    """
    t_start = time.perf_counter()
    jev_threshold = _require_unit_float(jev_threshold, "jev_threshold")
    eff_offline = bool(offline) or _is_env_offline()
    jev_model = _resolve_jev_model_slug()
    s2_model = _resolve_openrouter_floor_model()

    use_s1 = (jev_fn is not None) or (not eff_offline and _has_jev_api_key())
    use_s2 = (s2_fn is not None) or (not eff_offline and _has_openrouter_api_key())

    kept: list[dict[str, Any]] = []
    seen_sigs: set[str] = set()
    autophagy_dropped = 0
    s1_dropped = 0
    s2_dropped = 0
    deduped_count = 0
    s1_used = False
    s2_used = False
    jev_call_ids: list[str] = []
    jev_latencies: list[float] = []
    s2_latencies: list[float] = []
    cache_hits = 0
    total_tool_calls = 0
    total_s2_context_chars = 0
    s1_errors: list[str] = []
    s2_errors: list[str] = []
    actual_jev_model: str | None = None
    actual_s2_model: str | None = None

    for raw in candidates:
        if not isinstance(raw, Mapping):
            raise ValueError(f"Each candidate must be a Mapping, got {type(raw).__name__}")
        item = dict(raw)
        facts = extract_structural_facts_s0(item)
        item["structural_facts"] = facts
        if facts["is_autophagy_noise"]:
            autophagy_dropped += 1
            continue

        if use_s1:
            try:
                s1_res = (
                    jev_fn(item, jev_model)
                    if jev_fn is not None
                    else _default_s1_jev_gate(item, jev_model)
                )
                s1_used = True
                cid = str(s1_res.get("call_id") or "")
                if cid:
                    jev_call_ids.append(cid)
                actual_jev_model = str(s1_res.get("model") or jev_model)
                jev_latencies.append(float(s1_res.get("latency_ms", 0.0) or 0.0))
                p_yes = float(s1_res.get("p_yes", 1.0 if s1_res.get("is_genuine_scar", True) else 0.0))
                is_genuine = bool(s1_res.get("is_genuine_scar", p_yes >= jev_threshold))
                item["s1_signal_strength"] = float(s1_res.get("signal_strength", p_yes))
                item["s1_p_yes"] = p_yes
                item["s1_category"] = str(s1_res.get("category") or item.get("category") or "general")
                if not is_genuine or p_yes < jev_threshold:
                    s1_dropped += 1
                    continue
                if not item.get("category"):
                    item["category"] = item["s1_category"]
            except Exception as exc:
                s1_errors.append(f"{type(exc).__name__}: {exc}")

        if use_s2:
            try:
                s2_res = (
                    s2_fn(item, s2_model)
                    if s2_fn is not None
                    else _default_s2_openrouter_synthesize(
                        item,
                        s2_model,
                        repo_root=Path(repo_root) if repo_root else None,
                        cache_enabled=cache_enabled,
                    )
                )
                s2_used = True
                actual_s2_model = str(s2_res.get("model") or s2_model)
                s2_latencies.append(float(s2_res.get("latency_ms", 0.0) or 0.0))
                total_tool_calls += int(s2_res.get("tool_calls_count", 0) or 0)
                total_s2_context_chars += int(s2_res.get("context_chars", 0) or 0)
                if s2_res.get("cache_hit"):
                    cache_hits += 1
                if s2_res.get("is_noise"):
                    s2_dropped += 1
                    continue
                if s2_res.get("one_line_summary"):
                    item["synthesized_summary"] = str(s2_res["one_line_summary"])
                    item["title"] = item.get("title") or item["synthesized_summary"]
                if s2_res.get("category"):
                    item["category"] = str(s2_res["category"])
                if s2_res.get("expected_behavior") and not item.get("expected_behavior"):
                    item["expected_behavior"] = str(s2_res["expected_behavior"])
                sig = str(s2_res.get("dedupe_signature") or "").strip().lower()
                if sig:
                    if sig in seen_sigs:
                        deduped_count += 1
                        continue
                    seen_sigs.add(sig)
                    item["dedupe_signature"] = sig
            except Exception as exc:
                s2_errors.append(f"{type(exc).__name__}: {exc}")

        kept.append(item)

    if s1_used and s2_used:
        engine = "3gear_s0_s1_s2"
    elif s1_used:
        engine = "3gear_s0_s1"
    elif s2_used:
        engine = "3gear_s0_s2"
    else:
        engine = "deterministic_s0_offline"

    total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
    receipt = {
        "schema_version": SCAR_PIPELINE_RECEIPT_SCHEMA,
        "dag_path": SCAR_PIPELINE_SMARTSCRIPT_RELPATH.as_posix(),
        "engine": engine,
        "offline": eff_offline,
        "jev_call_id": jev_call_ids[0] if jev_call_ids else None,
        "jev_call_ids": jev_call_ids,
        "jev_model": actual_jev_model or (jev_model if use_s1 else None),
        "jev_latency_ms": round(sum(jev_latencies), 2) if jev_latencies else 0.0,
        "openrouter_model": actual_s2_model or (s2_model if use_s2 else None),
        "openrouter_latency_ms": round(sum(s2_latencies), 2) if s2_latencies else 0.0,
        "cache_hit": cache_hits > 0,
        "cache_hits": cache_hits,
        "tool_calls_count": total_tool_calls,
        "s2_context_chars": total_s2_context_chars,
        "latency_ms": total_ms,
        "input_count": len(candidates),
        "autophagy_noise_dropped": autophagy_dropped,
        "s1_noise_dropped": s1_dropped,
        "s2_noise_dropped": s2_dropped,
        "deduped_count": deduped_count,
        "signal_kept_count": len(kept),
        "s1_errors": s1_errors[:5],
        "s2_errors": s2_errors[:5],
    }
    return kept, receipt
