"""Persistent ``communication_profile`` & Blood S0 claim-locked humanizer.

Pure Python 3.10+ standard library. Loads ``communication_profile`` across
Fractalpus's canonical config precedence chain, enforces deterministic Blood S0
claim-locking for exact git SHAs, PR/issue refs, exit codes, counts/ratios, and
file paths, and optionally escalates to OpenRouter DeepSeek V4.1-1214 with
fail-open Jev 1.16 fidelity verification.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import time
from typing import Any
import urllib.error
import urllib.request

VALID_METAPHORS: frozenset[str] = frozenset({"kitchen", "pit_crew", "organism"})
VALID_STYLES: frozenset[str] = frozenset({"warm_banter", "executive_plain"})

_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_OPENROUTER_MODEL = "deepseek/deepseek-v4.1-flash-1214"

_METAPHOR_TITLES: dict[str, str] = {
    "kitchen": "Busy Restaurant Kitchen",
    "pit_crew": "Formula Pit Crew",
    "organism": "Living Organism",
}

_METAPHOR_GLOSSARIES: dict[str, dict[str, str]] = {
    "kitchen": {
        "orchestrator": "head chef",
        "subagent": "line cook",
        "worktree": "separate prep station",
        "smartscript": "laminated house recipe card",
        "merge train": "expediter pass",
        "circuit breaker": "fire suppression switch",
        "telemetry": "kitchen ticket rail",
        "stigmergic": "chalkboard order-board",
        "pheromone": "sticky note on the pass",
        "fail-closed": "refuse to plate an undercooked dish",
        "idempotent": "safe to re-run without double-salting",
        "backpressure": "holding new orders until the grill clears",
    },
    "pit_crew": {
        "orchestrator": "race engineer",
        "subagent": "wheel-gun specialist",
        "worktree": "dedicated pit bay",
        "smartscript": "drilled pit-stop checklist",
        "merge train": "pit-lane release",
        "circuit breaker": "red-flag pit lock",
        "telemetry": "pit-wall timing screen",
        "stigmergic": "pit-board signal",
        "pheromone": "chalk mark on the tire",
        "fail-closed": "keep the lollipop down until every nut clicks",
        "idempotent": "safe to re-torque without stripping the bolt",
        "backpressure": "stacking cars cleanly in pit lane",
    },
    "organism": {
        "orchestrator": "central nervous system",
        "subagent": "specialized cell",
        "worktree": "isolated cell membrane",
        "smartscript": "muscle memory reflex",
        "merge train": "clean cell division",
        "circuit breaker": "pain reflex that pulls the hand back",
        "telemetry": "vital signs monitor",
        "stigmergic": "chemical trail",
        "pheromone": "scent marker",
        "fail-closed": "immune gate that blocks bad cells",
        "idempotent": "homeostatic repeat",
        "backpressure": "pacing breath to match heart rate",
    },
}

# Pure-alpha 7-char English words that happen to only contain hex letters [a-f].
_HEX_WORD_STOPWORDS: frozenset[str] = frozenset({
    "acceded",
    "defaced",
    "effaced",
})

_SHA_RE = re.compile(r"(?<![A-Za-z0-9_])[0-9a-f]{7,40}(?![A-Za-z0-9_])")
_REF_RE = re.compile(r"(?<![A-Za-z0-9_])#\d+\b")
_EXIT_CODE_RE = re.compile(
    r"\b(?:exit_code=-?\d+|returncode=-?\d+|exit\s+code[:\s]+-?\d+|exited\s+with\s+code\s+-?\d+)\b",
    re.IGNORECASE,
)
_COUNT_RE = re.compile(
    r"(?:\$\d+(?:\.\d+)?|\b\d+/\d+\b|\b\d+(?:\.\d+)?%|\b\d+(?:\.\d+)?(?:ms|MB|KB|GB)\b)"
)
_OUTCOME_COUNT_RE = re.compile(
    r"(?:\b\d+\s+(?:passed|failed|failing|errors?|warnings?|skipped|xfailed|fixed|remaining|alarms?|findings?|gaps?|violations?|probes?|files?|tests?|prs?|issues?|p0s?|p1s?|p2s?)\b|"
    r"\b(?:p0|p1|p2|failed|passed|errors?|warnings?|skipped)=\d+\b)",
    re.IGNORECASE,
)
_STRUCTURED_ID_RE = re.compile(
    r"(?:https?://[^\s\"'<>|)\]]+|"
    r"`[^`]+`|"
    r"\b(?:branch|pr_url|commit_sha|sha|exit_code|returncode|status|path)=[^\s\"'<>|,;)\]]+|"
    r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+(?![A-Za-z0-9_.-]))"
)
_FILE_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\[^\s\"'<>|,;()\[\]]+|"
    r"(?<![A-Za-z0-9_.-])(?:/?\.?[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,10}\b)"
)
_EGRESS_SECRET_RE = re.compile(
    r"(?:BEGIN [A-Z ]*PRIVATE KEY[\s\S]*?END [A-Z ]*PRIVATE KEY|"
    r"sk-(?:or-v1-)?[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})"
)
_EGRESS_LOCAL_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\\\s\"'<>|]+|/Users/[^/\s\"'<>|]+|/home/[^/\s\"'<>|]+)"
)


@dataclass(frozen=True)
class CommunicationProfile:
    """Persistent user/repo preference for humanized reports and digests."""

    humanize_reports: bool = False
    metaphor: str = "kitchen"
    audience: str = "exhausted_founder"
    style: str = "warm_banter"
    preserve_exact_receipts: bool = True
    max_hook_budget_ms: float = 50.0
    enable_llm_escalation: bool = False
    mobile_scannable: bool = False
    mode: str = "auto"
    source: str = "default"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _dedup_ordered(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        cleaned = item.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


def _apply_profile_layer(
    state: dict[str, Any],
    raw_block: Mapping[str, Any],
    layer_name: str,
) -> None:
    touched = False
    if "humanize_reports" in raw_block and isinstance(raw_block["humanize_reports"], bool):
        state["humanize_reports"] = raw_block["humanize_reports"]
        touched = True
    raw_metaphor = raw_block.get("metaphor")
    if isinstance(raw_metaphor, str) and raw_metaphor.strip() in VALID_METAPHORS:
        state["metaphor"] = raw_metaphor.strip()
        touched = True
    raw_audience = raw_block.get("audience")
    if isinstance(raw_audience, str) and raw_audience.strip():
        state["audience"] = raw_audience.strip()
        touched = True
    raw_style = raw_block.get("style")
    if isinstance(raw_style, str) and raw_style.strip() in VALID_STYLES:
        state["style"] = raw_style.strip()
        touched = True
    if "preserve_exact_receipts" in raw_block and isinstance(raw_block["preserve_exact_receipts"], bool):
        state["preserve_exact_receipts"] = raw_block["preserve_exact_receipts"]
        touched = True
    raw_budget = raw_block.get("max_hook_budget_ms")
    if (
        isinstance(raw_budget, (int, float))
        and not isinstance(raw_budget, bool)
        and float(raw_budget) > 0.0
    ):
        state["max_hook_budget_ms"] = float(raw_budget)
        touched = True
    if "enable_llm_escalation" in raw_block and isinstance(raw_block["enable_llm_escalation"], bool):
        state["enable_llm_escalation"] = raw_block["enable_llm_escalation"]
        touched = True
    if "mobile_scannable" in raw_block and isinstance(raw_block["mobile_scannable"], bool):
        state["mobile_scannable"] = raw_block["mobile_scannable"]
        touched = True
    raw_mode = raw_block.get("mode")
    if isinstance(raw_mode, str) and raw_mode.strip():
        state["mode"] = raw_mode.strip().lower()
        touched = True
    if touched:
        state["source"] = layer_name


def _read_profile_block(path: Path) -> Mapping[str, Any] | None:
    try:
        if not path.is_file():
            return None
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    if not isinstance(parsed, Mapping):
        return None
    block = parsed.get("communication_profile")
    if isinstance(block, Mapping):
        return block
    return None


def _discover_plugin_config_path() -> Path:
    env_plugin = os.environ.get("PLUGIN_ROOT", "").strip() or os.environ.get("FRACTALPUS_ROOT", "").strip()
    if env_plugin:
        cand = Path(env_plugin) / "fractalpus.config.json"
        if cand.is_file():
            return cand
    return Path(__file__).resolve().parents[2] / "fractalpus.config.json"


def load_communication_profile(
    repo_root: str | Path | None = None,
    config_path: str | Path | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> CommunicationProfile:
    """Load ``communication_profile`` in canonical precedence order (fail-open).

    Precedence (lowest -> highest):
      1. Plugin ``fractalpus.config.json``
      2. User ``~/.config/fractalpus/config.json`` -> ``~/.fractalpus/config.json``
         (or ``$FRACTALPUS_USER_CONFIG`` when set)
      3. ``<repo>/.ops/fractalpus.json``
      4. ``<repo>/.ops/fractalpus.local.json``
      5. Explicit ``config_path``
      6. ``overrides``
    """
    state: dict[str, Any] = CommunicationProfile().to_dict()

    layers: list[tuple[str, Path]] = [
        ("plugin", _discover_plugin_config_path()),
    ]

    env_user = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if env_user:
        layers.append(("user", Path(env_user)))
    else:
        home = Path.home()
        layers.append(("user", home / ".config" / "fractalpus" / "config.json"))
        layers.append(("user", home / ".fractalpus" / "config.json"))

    resolved_repo = Path(repo_root) if repo_root is not None else Path.cwd()
    ops_dir = resolved_repo / ".ops"
    layers.append(("repo", ops_dir / "fractalpus.json"))
    layers.append(("repo_local", ops_dir / "fractalpus.local.json"))

    if config_path is not None:
        layers.append(("config_path", Path(config_path)))

    for layer_name, path in layers:
        block = _read_profile_block(path)
        if block is not None:
            _apply_profile_layer(state, block, layer_name)

    if isinstance(overrides, Mapping):
        nested = overrides.get("communication_profile")
        target = nested if isinstance(nested, Mapping) else overrides
        _apply_profile_layer(state, target, "overrides")

    return CommunicationProfile(
        humanize_reports=bool(state["humanize_reports"]),
        metaphor=str(state["metaphor"]),
        audience=str(state["audience"]),
        style=str(state["style"]),
        preserve_exact_receipts=bool(state["preserve_exact_receipts"]),
        max_hook_budget_ms=float(state["max_hook_budget_ms"]),
        enable_llm_escalation=bool(state["enable_llm_escalation"]),
        mobile_scannable=bool(state.get("mobile_scannable", False)),
        mode=str(state.get("mode") or "auto"),
        source=str(state["source"]),
    )


def extract_locked_receipts(text: str) -> dict[str, list[str]]:
    """Deterministically extract Blood S0 locked receipts from ``text``."""
    raw = text or ""

    file_paths = _dedup_ordered(
        [m.group(0).rstrip(".,;:)") for m in _FILE_PATH_RE.finditer(raw)]
    )

    shas: list[str] = []
    for m in _SHA_RE.finditer(raw):
        tok = m.group(0)
        if tok.isdigit():
            continue
        if tok in _HEX_WORD_STOPWORDS:
            continue
        shas.append(tok)
    shas = _dedup_ordered(shas)

    refs = _dedup_ordered([m.group(0) for m in _REF_RE.finditer(raw)])
    exit_codes = _dedup_ordered([m.group(0) for m in _EXIT_CODE_RE.finditer(raw)])
    raw_counts = [m.group(0) for m in _COUNT_RE.finditer(raw)]
    raw_counts.extend(
        re.sub(r"\s+", " ", m.group(0).strip()) for m in _OUTCOME_COUNT_RE.finditer(raw)
    )
    counts = _dedup_ordered(raw_counts)

    return {
        "shas": shas,
        "refs": refs,
        "exit_codes": exit_codes,
        "counts": counts,
        "file_paths": file_paths,
    }


def _flatten_locked_tokens(receipts: Mapping[str, list[str]]) -> list[str]:
    ordered: list[str] = []
    for key in ("shas", "refs", "exit_codes", "counts", "file_paths"):
        ordered.extend(receipts.get(key) or [])
    return _dedup_ordered(ordered)


def _token_present_exact(token: str, candidate: str) -> bool:
    """Return True only when ``token`` appears as a complete boundary-delimited token."""
    pattern = re.compile(rf"(?<![A-Za-z0-9_./\\$-]){re.escape(token)}(?![A-Za-z0-9_./\\$-])")
    return bool(pattern.search(candidate))


def verify_locked_receipts(original_text: str, candidate_text: str) -> dict[str, Any]:
    """Verify every locked receipt from ``original_text`` survives verbatim in ``candidate_text``."""
    orig_receipts = extract_locked_receipts(original_text)
    tokens = _flatten_locked_tokens(orig_receipts)
    candidate = candidate_text or ""
    cand_receipts = extract_locked_receipts(candidate)

    cand_by_cat: dict[str, set[str]] = {
        "shas": set(cand_receipts["shas"]),
        "refs": set(cand_receipts["refs"]),
        "exit_codes": {re.sub(r"\s+", " ", t.strip()).lower() for t in cand_receipts["exit_codes"]},
        "counts": {re.sub(r"\s+", " ", t.strip()).lower() for t in cand_receipts["counts"]},
        "file_paths": set(cand_receipts["file_paths"]),
    }

    missing: list[str] = []
    seen_missing: set[str] = set()
    for cat in ("shas", "refs", "exit_codes", "counts", "file_paths"):
        cand_set = cand_by_cat[cat]
        for tok in orig_receipts.get(cat) or []:
            key = re.sub(r"\s+", " ", tok.strip()).lower() if cat in ("exit_codes", "counts") else tok
            if key not in cand_set and tok not in seen_missing:
                seen_missing.add(tok)
                missing.append(tok)

    total = len(tokens)
    preserved_ratio = 1.0 if total == 0 else round((total - len(missing)) / total, 4)
    return {
        "preserved": len(missing) == 0,
        "missing": missing,
        "locked_count": total,
        "preserved_ratio": preserved_ratio,
    }


def _scrub_egress_for_llm(text: str) -> str:
    """Scrub secrets and machine-local user paths before sending text to an LLM."""
    scrubbed = _EGRESS_SECRET_RE.sub("[REDACTED_SECRET]", text or "")
    scrubbed = _EGRESS_LOCAL_PATH_RE.sub("[LOCAL_HOME]", scrubbed)
    return scrubbed


def _deterministic_claim_locked_rewrite(
    text: str,
    *,
    metaphor: str,
    style: str,
) -> str:
    """Fast deterministic lexicon rewrite that protects locked receipt tokens."""
    key = metaphor if metaphor in _METAPHOR_GLOSSARIES else "kitchen"
    glossary = _METAPHOR_GLOSSARIES[key]

    receipts = extract_locked_receipts(text)
    structured_ids = [m.group(0) for m in _STRUCTURED_ID_RE.finditer(text or "")]
    tokens = sorted(
        _dedup_ordered([*structured_ids, *_flatten_locked_tokens(receipts)]),
        key=len,
        reverse=True,
    )

    protected = text or ""
    placeholders: dict[str, str] = {}
    for idx, tok in enumerate(tokens):
        sentinel = f"__LOCKED_RECEIPT_{idx}__"
        if tok in protected:
            protected = protected.replace(tok, sentinel)
            placeholders[sentinel] = tok

    translated = protected
    for term, human in sorted(glossary.items(), key=lambda kv: -len(kv[0])):
        pattern = re.compile(rf"\b{re.escape(term)}\b", re.IGNORECASE)
        if pattern.search(translated):
            translated = pattern.sub(human, translated)

    for sentinel, tok in placeholders.items():
        translated = translated.replace(sentinel, tok)

    cleaned = translated.strip()
    if not cleaned:
        return ""
    if style == "warm_banter":
        return f"Think of it like a {_METAPHOR_TITLES[key].lower()}: {cleaned}"
    return f"Plain takeaway: {cleaned}"


def _resolve_openrouter_key() -> str | None:
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key:
        return env_key
    secrets_path = Path.home() / ".fractalpus" / "secrets.json"
    if secrets_path.is_file():
        try:
            data = json.loads(secrets_path.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                key = str(data.get("openrouter_api_key") or "").strip()
                if key:
                    return key
        except Exception:
            return None
    return None


def _call_openrouter_escalation(prompt: str, system_prompt: str, timeout_s: float = 15.0) -> str | None:
    api_key = _resolve_openrouter_key()
    if not api_key:
        return None
    payload = {
        "model": _OPENROUTER_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.3,
        "provider": {"sort": "price", "allow_fallbacks": True},
    }
    url = (os.environ.get("FRACTALPUS_OPENROUTER_URL") or _OPENROUTER_URL).strip()
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/josh-p-dev/Fractalpus",
            "X-Title": "Fractalpus",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        choices = body.get("choices") or []
        if choices and isinstance(choices[0], Mapping):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "").strip()
            return content or None
    except (OSError, urllib.error.URLError, ValueError, json.JSONDecodeError):
        return None
    return None


def format_mobile_scannable(
    text: str,
    *,
    lead_in: str = "",
    max_bullet_chars: int = 160,
) -> str:
    """Format prose into concise mobile-scannable bullets while preserving exact receipts."""
    raw = (text or "").strip()
    if not raw:
        return lead_in.strip()

    chunks: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("- ", "* ", "• ")):
            chunks.append(stripped[2:].strip())
            continue
        if "|" in stripped and len(stripped.split("|")) >= 2:
            for part in stripped.split("|"):
                cleaned = part.strip()
                if cleaned:
                    chunks.append(cleaned)
            continue
        # Split long multi-sentence lines into scannable bullets without breaking abbreviations/versions
        if len(stripped) > max_bullet_chars:
            sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9#`])", stripped)
            for sent in sentences:
                s = sent.strip()
                if s:
                    chunks.append(s)
        else:
            chunks.append(stripped)

    lines: list[str] = []
    if lead_in.strip():
        lines.append(lead_in.strip())
    for chunk in chunks:
        lines.append(f"- {chunk}")
    formatted = "\n".join(lines)

    check = verify_locked_receipts(raw, formatted)
    if not check["preserved"] and check["missing"]:
        anchor = ", ".join(check["missing"])
        formatted = f"{formatted}\n- Verified Receipts: {anchor}"
    return formatted


def humanize_with_profile(
    text: str,
    *,
    profile: CommunicationProfile | None = None,
    repo_root: str | Path | None = None,
    mode: str = "auto",
    deterministic: bool | None = None,
    mobile_scannable: bool | None = None,
    llm_fn: Callable[[str, str], str | None] | None = None,
    jev_fidelity_fn: Callable[[str, str], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Humanize ``text`` according to ``CommunicationProfile`` with Blood S0 claim-locking."""
    t0 = time.perf_counter()
    resolved = profile if profile is not None else load_communication_profile(repo_root=repo_root)
    effective_mode = (mode or resolved.mode or "auto").strip().lower()
    effective_mobile = (
        bool(mobile_scannable) if mobile_scannable is not None else bool(resolved.mobile_scannable)
    )

    if not resolved.humanize_reports:
        out_text = format_mobile_scannable(text) if effective_mobile else text
        return {
            "humanized": False,
            "text": out_text,
            "metaphor": resolved.metaphor,
            "audience": resolved.audience,
            "style": resolved.style,
            "mode": effective_mode,
            "mobile_scannable": effective_mobile,
            "engine": "passthrough",
            "claims_preserved": True,
            "claims_preserved_ratio": 1.0,
            "missing_receipts": [],
            "fallback_used": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "profile_source": resolved.source,
        }

    det_output = _deterministic_claim_locked_rewrite(
        text,
        metaphor=resolved.metaphor,
        style=resolved.style,
    )
    candidate = det_output
    engine = "blood_s0_deterministic"
    fallback_used = False

    force_det = deterministic is True or effective_mode in {"offline", "deterministic", "mock"}
    allow_llm = (not force_det) and resolved.enable_llm_escalation and bool((text or "").strip())

    if allow_llm:
        system_prompt = (
            f"Rewrite this engineering update for audience '{resolved.audience}' using a "
            f"'{resolved.metaphor}' metaphor in '{resolved.style}' style. "
            "Preserve EVERY commit SHA, #issue/#PR ref, exit code, number/ratio/percentage, and file path verbatim."
        )
        scrubbed_draft = _scrub_egress_for_llm(det_output)
        prompt = f"Draft:\n{scrubbed_draft}"
        llm_out: str | None = None
        try:
            caller = llm_fn if llm_fn is not None else _call_openrouter_escalation
            llm_out = caller(prompt, system_prompt)
        except Exception:
            llm_out = None

        if isinstance(llm_out, str) and llm_out.strip():
            jev_ok = True
            if jev_fidelity_fn is not None:
                try:
                    jev_res = jev_fidelity_fn(text, llm_out)
                    if isinstance(jev_res, Mapping):
                        if jev_res.get("ok") is False or jev_res.get("preserved") is False:
                            jev_ok = False
                except Exception:
                    # Strictly fail-open on Jev errors; S0 claim-lock still enforces verbatim receipts.
                    jev_ok = True
            if jev_ok:
                candidate = llm_out.strip()
                engine = "yin_yang_blood_s0+openrouter_deepseek_v4_1_1214"
            else:
                fallback_used = True

    if effective_mobile:
        candidate = format_mobile_scannable(candidate)

    if resolved.preserve_exact_receipts:
        check = verify_locked_receipts(text, candidate)
        if not check["preserved"]:
            fallback_used = True
            if candidate != det_output:
                candidate = det_output
                engine = "blood_s0_deterministic_fallback"
                check = verify_locked_receipts(text, candidate)
            if not check["preserved"] and check["missing"]:
                anchor = ", ".join(check["missing"])
                candidate = f"{candidate}\n[Verified Receipts: {anchor}]".strip()
                check = verify_locked_receipts(text, candidate)
    else:
        check = verify_locked_receipts(text, candidate)

    return {
        "humanized": True,
        "text": candidate,
        "metaphor": resolved.metaphor,
        "audience": resolved.audience,
        "style": resolved.style,
        "mode": effective_mode,
        "mobile_scannable": effective_mobile,
        "engine": engine,
        "claims_preserved": bool(check["preserved"]),
        "claims_preserved_ratio": float(check["preserved_ratio"]),
        "missing_receipts": list(check["missing"]),
        "fallback_used": fallback_used,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "profile_source": resolved.source,
    }


def _render_handoff_source(payload: Mapping[str, Any]) -> str:
    """Build a concise factual source line from DONE.json or shift handoff payload."""
    parts: list[str] = []
    for key in ("summary", "deliverable", "status"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    for key in ("pr_url", "commit_sha", "sha", "branch"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(f"{key}={val.strip()}")
    if "exit_code" in payload and payload["exit_code"] is not None:
        parts.append(f"exit_code={payload['exit_code']}")
    issue = payload.get("issue") or payload.get("issue_number")
    if issue is not None:
        s_issue = str(issue).strip()
        if s_issue:
            parts.append(s_issue if s_issue.startswith("#") else f"#{s_issue}")
    files = payload.get("files_changed") or payload.get("files")
    if isinstance(files, (list, tuple)) and files:
        file_strs = [str(f).strip() for f in files[:6] if str(f).strip()]
        if file_strs:
            parts.append("files: " + ", ".join(file_strs))
    if not parts:
        try:
            parts.append(json.dumps(dict(payload), sort_keys=True)[:500])
        except Exception:
            parts.append(str(payload)[:500])
    return " | ".join(parts)


def humanize_done_or_handoff(
    payload: Mapping[str, Any],
    *,
    profile: CommunicationProfile | None = None,
    repo_root: str | Path | None = None,
    deterministic: bool = True,
) -> dict[str, Any]:
    """Build a concise claim-locked digest for ``DONE.json`` or shift handoff dicts."""
    source_text = _render_handoff_source(payload)
    res = humanize_with_profile(
        source_text,
        profile=profile,
        repo_root=repo_root,
        deterministic=deterministic,
    )
    return {
        "humanized": bool(res["humanized"]),
        "digest": str(res["text"]),
        "metaphor": str(res["metaphor"]),
        "claims_preserved": bool(res["claims_preserved"]),
        "claims_preserved_ratio": float(res["claims_preserved_ratio"]),
        "elapsed_ms": float(res["elapsed_ms"]),
        "engine": str(res["engine"]),
    }


def get_dyadic_showrunner_personas(
    host_a: str = "Maya",
    host_b: str = "Leo",
    *,
    regime: str = "divergent",
    craft_lens: str = "",
) -> dict[str, Any]:
    """Return active default-ON dyadic showrunner persona specs (``a_1 -> a_2``)."""
    from fractalpus.humanizer.dyadic_showrunner import compile_host_personas

    return compile_host_personas(
        host_a,
        host_b,
        regime=regime,
        craft_lens=craft_lens,
    )


__all__ = [
    "CommunicationProfile",
    "VALID_METAPHORS",
    "VALID_STYLES",
    "extract_locked_receipts",
    "format_mobile_scannable",
    "get_dyadic_showrunner_personas",
    "humanize_done_or_handoff",
    "humanize_with_profile",
    "load_communication_profile",
    "verify_locked_receipts",
]
