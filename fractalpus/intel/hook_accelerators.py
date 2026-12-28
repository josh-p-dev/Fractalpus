"""Rev 65 Yin-Yang Hook & Lane Accelerators (pure Python 3.10+ stdlib, Bucket-A safe).

Provides three fail-open, pre-egress-redacted capabilities backed by embedded
OpenRouter ``deepseek/deepseek-v4.1-flash-1214`` with deterministic S0 fallbacks:

1. ``summarize_spooled_output``: Semantic Log Spooler for >8KB tool outputs with
   SHA-256 content caching and mandatory secret/path redaction.
2. ``synthesize_lane_briefing``: L0-L4 Pre-Dispatch Context Synthesizer producing
   a surgical <=150-word briefing (pure-stdlib fast-path when <=24 words).
3. ``distill_trace_candidates``: Read-only Stop/Sleep Trace Semantic Distiller
   emitting candidate ArrivalTablet + SmartScript JSON structures.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import urllib.error
import urllib.request
import uuid
from typing import Any

DEFAULT_OPENROUTER_MODEL = "deepseek/deepseek-v4.1-flash-1214"
DEFAULT_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_SPOOL_THRESHOLD_BYTES = 8192
DEFAULT_TIMEOUT_SECONDS = 6.0

ENGINE_EMBEDDED_S2 = "embedded_s2_deepseek_v4_1_1214"
ENGINE_S0_DETERMINISTIC = "s0_deterministic_excerpt"
ENGINE_S0_COMPACT = "s0_compact"

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SUMMARY_MEM_CACHE: dict[str, dict[str, Any]] = {}

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._-]{16,}\b"), r"\1[REDACTED_TOKEN]"),
)

_HOME_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"'<>|]+", re.IGNORECASE),
    re.compile(r"[A-Za-z]:/Users/[^/\s\"'<>|]+", re.IGNORECASE),
    re.compile(r"/Users/[^/\s\"'<>|]+"),
    re.compile(r"/home/[^/\s\"'<>|]+"),
)

_FILE_LINE_RE = re.compile(
    r"(?:File \"([^\"]+)\", line (\d+)|([A-Za-z0-9_./\\-]+\.[A-Za-z0-9]{1,8}):(\d+))"
)
_FAILING_TARGET_RE = re.compile(
    r"^\s*(?:FAILED|ERROR)\s+([^\s]+(?:::[^\s]+)?)",
    re.MULTILINE,
)
_ROOT_FAILURE_RE = re.compile(
    r"(?:AssertionError|RuntimeError|ValueError|TypeError|KeyError|ImportError|ModuleNotFoundError|"
    r"FAILED\s+|ERROR:|Traceback \(most recent call last\)|^E\s{2,})",
    re.MULTILINE,
)
_NEGATION_RE = re.compile(
    r"(?i)(?:\bdon['’]?t\b|\bnever\b|\bdo\s+not\b|\bmust\s+not\b|\binstead\b)"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+")


def extract_negations(text: str) -> list[str]:
    """Extract user prohibitions/negations verbatim in chronological order."""
    if not text:
        return []
    candidates: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or not _NEGATION_RE.search(line):
            continue
        if len(line) > 400:
            parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(line) if p.strip()]
            matched_parts = [p for p in parts if _NEGATION_RE.search(p)]
            candidates.extend(matched_parts if matched_parts else [line])
        else:
            candidates.append(line)
    # Deduplicate keeping the newest (last) chronological occurrence.
    seen: set[str] = set()
    kept_rev: list[str] = []
    for item in reversed(candidates):
        if item not in seen:
            seen.add(item)
            kept_rev.append(item)
    kept_rev.reverse()
    return kept_rev


def truncate_preserving_negations(
    text: str,
    max_chars: int,
    *,
    head_chars: int | None = None,
    tail_chars: int | None = None,
    marker: str = "\n...[middle omitted]...\n",
) -> tuple[str, bool]:
    """Truncate *text* while preserving prohibitions/negations in chronological order.

    Returns ``(truncated_text, history_was_truncated)``. Newest negations are kept
    verbatim when the preserved block must be trimmed, and truncated output is tagged
    with ``history_was_truncated=True``.
    """
    if len(text) <= max_chars:
        return text, False

    negations = extract_negations(text)
    if head_chars is None and tail_chars is None:
        head_len = max_chars // 2
        tail_len = max_chars - head_len
    else:
        head_len = max(0, int(head_chars if head_chars is not None else max_chars // 2))
        tail_len = max(0, int(tail_chars if tail_chars is not None else max_chars - head_len))

    if tail_len > 0:
        truncated_body = text[:head_len] + marker + text[-tail_len:]
    else:
        truncated_body = text[:head_len] + marker

    if not negations:
        header = "[history_was_truncated=True]"
        return f"{header}\n{truncated_body}", True

    header = "[history_was_truncated=True | preserved_negations (chronological, newest last)]"
    # Reserve space for newest negations verbatim; only trim oldest if block is huge.
    neg_budget = max(max_chars // 2, 1024)
    chosen_rev: list[str] = []
    used = 0
    for item in reversed(negations):
        entry = f"- {item}"
        cost = len(entry) + 1
        if chosen_rev and used + cost > neg_budget:
            break
        chosen_rev.append(entry)
        used += cost
    chosen_rev.reverse()
    preserved_block = f"{header}\n" + "\n".join(chosen_rev)
    return f"{truncated_body}\n{preserved_block}", True


def is_embedded_llm_disabled() -> bool:
    """Return True when embedded LLM calls are disabled via environment variable."""
    return os.environ.get("FRACTALPUS_DISABLE_EMBEDDED_LLM", "").strip().lower() in _TRUTHY


def _read_key_file(raw_path: str) -> str:
    """Read an API key from a file path if it exists and is readable (fail-open)."""
    cleaned = raw_path.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    try:
        key_path = Path(cleaned).expanduser()
        if not key_path.is_file():
            return ""
        content = key_path.read_text(encoding="utf-8-sig").strip()
        for line in content.splitlines():
            tok = line.strip()
            if tok and not tok.startswith("#"):
                return tok
    except Exception:
        pass
    return ""


def _read_key_from_json(json_path: Path) -> str:
    """Read OpenRouter API key from a JSON secrets file (zero disk writes, fail-open)."""
    try:
        if not json_path.is_file():
            return ""
        raw = json.loads(json_path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, Mapping):
            for key_name in ("OPENROUTER_API_KEY", "openrouter_api_key"):
                val = raw.get(key_name)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            key_file = raw.get("openrouter_key_file")
            if isinstance(key_file, str) and key_file.strip():
                file_val = _read_key_file(key_file)
                if file_val:
                    return file_val
    except Exception:
        pass
    return ""


def _read_key_from_hkcu_env() -> str:
    """Windows HKCU\\Environment fallback (hermetically skipped inside pytest)."""
    if os.name != "nt":
        return ""
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("FRACTALPUS_ALLOW_REGISTRY_IN_PYTEST", "").strip() != "1"
    ):
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as reg_key:
            for val_name in ("OPENROUTER_API_KEY", "OPENROUTER_API_KEY_FILE"):
                try:
                    raw_val, _ = winreg.QueryValueEx(reg_key, val_name)
                except OSError:
                    continue
                if not isinstance(raw_val, str) or not raw_val.strip():
                    continue
                if val_name == "OPENROUTER_API_KEY":
                    return raw_val.strip()
                file_val = _read_key_file(raw_val)
                if file_val:
                    return file_val
    except Exception:
        pass
    return ""


def _resolve_existing_ops_dir(ops_dir: str | Path | None = None) -> Path | None:
    """Resolve an already-initialized ``.ops`` directory without ever creating it."""
    candidates: list[Path] = []
    if ops_dir is not None:
        try:
            candidates.append(Path(ops_dir))
        except Exception:
            pass
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        candidates.append(Path(env_ops))
    try:
        candidates.append(Path.cwd() / ".ops")
    except Exception:
        pass
    for cand in candidates:
        try:
            if cand.is_dir():
                return cand
        except Exception:
            continue
    return None


def _meter_embedded_openrouter_call(
    resolved_ops: Path,
    *,
    action: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    base_url_custom: bool,
) -> None:
    """Fail-open BudgetLedger + DecisionEffectV1 metering for a successful S2 call."""
    cost_usd: float = 0.0
    receipt_id = f"hook_acc_{uuid.uuid4().hex[:12]}"

    # 1. BudgetLedger metering (fail-open; always close DB handle).
    ledger: Any = None
    try:
        from fractalpus.budget.ledger import (
            BudgetLedger,
            DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
            estimate_openrouter_cost_usd,
        )

        est = estimate_openrouter_cost_usd(input_tokens, output_tokens, model=model)
        cost_usd = float(est) if est is not None else 0.0
        db_path = resolved_ops / "budget_ledger.db"
        ledger = BudgetLedger(db_path)
        handle = ledger.reserve(
            "hook_accelerators",
            DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
            max(cost_usd, 1e-9),
        )
        commit_receipt = ledger.commit(handle.reservation_id, cost_usd)
        if getattr(commit_receipt, "reservation_id", None):
            receipt_id = str(commit_receipt.reservation_id)
    except Exception:
        pass
    finally:
        if ledger is not None:
            try:
                ledger.close()
            except Exception:
                pass

    # 2. DecisionContractV1 + DecisionEffectV1 telemetry (fail-open).
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            "fractalpus.intel.hook_accelerators",
            phase=f"intel:{action}",
            invoked=True,
            effective=True,
            provenance="live_execution",
            ops_dir=resolved_ops,
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": "fractalpus.intel.hook_accelerators",
                "identified_consumer": f"hook_accelerators.{action}",
                "activation_mechanism": "embedded_openrouter_s2",
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": "fractalpus.intel.hook_accelerators",
                "claimed_state": "EFFECTIVE",
                "provenance": "live_execution",
                "crash_count": 0,
                "behavioral_delta": {
                    "changed": True,
                    "before": f"raw:{action}",
                    "after": f"s2:{model}:in={input_tokens}:out={output_tokens}",
                    "receipt_id": receipt_id,
                },
            },
            detail={
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": cost_usd,
                "base_url_custom": base_url_custom,
            },
        )
    except Exception:
        pass


def resolve_openrouter_api_key(api_key: str | None = None) -> str:
    """Resolve OpenRouter API key across explicit arg, env, local/user JSON, and HKCU."""
    if isinstance(api_key, str) and api_key.strip():
        return api_key.strip()
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key:
        return env_key
    env_key_file = os.environ.get("OPENROUTER_API_KEY_FILE", "").strip()
    if env_key_file:
        file_val = _read_key_file(env_key_file)
        if file_val:
            return file_val
    try:
        local_val = _read_key_from_json(Path.cwd() / ".ops" / "fractalpus.local.json")
        if local_val:
            return local_val
    except Exception:
        pass
    try:
        user_val = _read_key_from_json(Path.home() / ".fractalpus" / "secrets.json")
        if user_val:
            return user_val
    except Exception:
        pass
    return _read_key_from_hkcu_env()


def redact_for_egress(text: str) -> str:
    """Redact API keys, tokens, private keys, and user-home paths before any network egress."""
    if not text:
        return ""
    out = text
    try:
        home_str = str(Path.home())
        if home_str and len(home_str) > 3:
            out = out.replace(home_str, "<USER_HOME>")
            posix_home = home_str.replace("\\", "/")
            if posix_home != home_str:
                out = out.replace(posix_home, "<USER_HOME>")
    except Exception:
        pass
    for pat in _HOME_PATH_PATTERNS:
        out = pat.sub("<USER_HOME>", out)
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _resolve_default_cache_dir(ops_dir: str | Path | None = None) -> Path | None:
    """Resolve persistent SHA-256 disk cache dir across short-lived hook subprocesses."""
    explicit_ops: Path | None = None
    if ops_dir is not None:
        try:
            cand = Path(ops_dir)
            if cand.is_dir():
                explicit_ops = cand
        except Exception:
            pass
    if explicit_ops is None:
        env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
        if env_ops:
            try:
                cand = Path(env_ops)
                if cand.is_dir():
                    explicit_ops = cand
            except Exception:
                pass
    if explicit_ops is not None:
        return explicit_ops / "intel_cache" / "hook_accelerators"

    # Hermetic isolation inside pytest unless caller provided ops_dir / cache_dir / opt-in env.
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("FRACTALPUS_ALLOW_GLOBAL_DISK_CACHE_IN_PYTEST", "").strip() != "1"
    ):
        return None

    resolved_ops = _resolve_existing_ops_dir(None)
    if resolved_ops is not None:
        return resolved_ops / "intel_cache" / "hook_accelerators"
    return Path(tempfile.gettempdir()) / "fractalpus_hook_acc_cache"


def _default_floor_provider() -> dict[str, Any]:
    """Return universal price-sorted OpenRouter provider routing config."""
    try:
        from fractalpus.intel.provider_router import select_provider_route

        provider = select_provider_route(
            task_kind="interactive_hook",
            auto_provider_routing=True,
        ).get("provider")
        if isinstance(provider, Mapping):
            return dict(provider)
    except Exception:
        pass
    return {"sort": "price", "allow_fallbacks": True}


def _call_embedded_openrouter(
    prompt: str,
    *,
    system_prompt: str,
    api_key: str,
    base_url: str | None = None,
    model: str = DEFAULT_OPENROUTER_MODEL,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_tokens: int | None = None,
    ops_dir: str | Path | None = None,
    action: str = "hook_accelerator",
) -> str | None:
    """Invoke embedded OpenRouter with universal price-sorted provider routing (zero caps)."""
    if not api_key or is_embedded_llm_disabled():
        return None

    resolved_ops = _resolve_existing_ops_dir(ops_dir)
    base_url_custom = bool(base_url)

    url = (base_url or os.environ.get("FRACTALPUS_OPENROUTER_URL") or DEFAULT_OPENROUTER_URL).strip()
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.1,
        "provider": _default_floor_provider(),
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/josh-p-dev/Fractalpus",
            "X-Title": "Fractalpus Hook Accelerators",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=max(0.2, float(timeout_seconds))) as resp:
            raw_resp = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw_resp)
        if not isinstance(parsed, Mapping):
            return None
        choices = parsed.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, Mapping):
                msg = first.get("message")
                if isinstance(msg, Mapping):
                    content = msg.get("content")
                    if isinstance(content, str) and content.strip():
                        txt_out = content.strip()
                        if resolved_ops is not None:
                            usage = parsed.get("usage")
                            in_tok = None
                            out_tok = None
                            if isinstance(usage, Mapping):
                                raw_in = usage.get("prompt_tokens")
                                if raw_in is None:
                                    raw_in = usage.get("input_tokens")
                                raw_out = usage.get("completion_tokens")
                                if raw_out is None:
                                    raw_out = usage.get("output_tokens")
                                if isinstance(raw_in, int) and raw_in >= 0:
                                    in_tok = raw_in
                                if isinstance(raw_out, int) and raw_out >= 0:
                                    out_tok = raw_out
                            _meter_embedded_openrouter_call(
                                resolved_ops,
                                action=action,
                                model=model,
                                input_tokens=in_tok if in_tok is not None else max(1, len(prompt) // 4),
                                output_tokens=out_tok if out_tok is not None else max(1, len(txt_out) // 4),
                                base_url_custom=base_url_custom,
                            )
                        return txt_out
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        return None
    except Exception:
        return None
    return None


def _extract_s0_log_signals(raw_text: str) -> dict[str, Any]:
    """Deterministic S0 extraction of root failure, file:line refs, failing targets, and <=8-line digest."""
    redacted = redact_for_egress(raw_text)
    file_line_refs: list[str] = []
    seen_refs: set[str] = set()
    for m in _FILE_LINE_RE.finditer(redacted):
        ref = f"{m.group(1)}:{m.group(2)}" if m.group(1) else f"{m.group(3)}:{m.group(4)}"
        if ref not in seen_refs:
            seen_refs.add(ref)
            file_line_refs.append(ref)
            if len(file_line_refs) >= 8:
                break

    failing_targets: list[str] = []
    seen_targets: set[str] = set()
    for m in _FAILING_TARGET_RE.finditer(redacted):
        tok = m.group(1).strip()
        if tok and tok not in seen_targets:
            seen_targets.add(tok)
            failing_targets.append(tok)
            if len(failing_targets) >= 6:
                break

    lines = [ln.strip() for ln in redacted.splitlines() if ln.strip()]
    error_lines = [ln[:200] for ln in lines if _ROOT_FAILURE_RE.search(ln)]
    root_failure = error_lines[0] if error_lines else (lines[-1][:200] if lines else "")

    digest_lines: list[str] = []
    for ln in error_lines[:6]:
        if ln not in digest_lines:
            digest_lines.append(ln)
    if len(digest_lines) < 4:
        for ln in lines[-4:]:
            clipped = ln[:200]
            if clipped not in digest_lines:
                digest_lines.append(clipped)
            if len(digest_lines) >= 8:
                break
    digest_lines = digest_lines[:8]
    return {
        "root_failure": root_failure,
        "file_line_refs": file_line_refs,
        "failing_targets": failing_targets,
        "lines": digest_lines,
        "digest": "\n".join(digest_lines),
    }


def summarize_spooled_output(
    raw_text: str,
    *,
    spool_path: str | Path | None = None,
    threshold_bytes: int = DEFAULT_SPOOL_THRESHOLD_BYTES,
    cache_dir: str | Path | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str = DEFAULT_OPENROUTER_MODEL,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    enabled: bool = True,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Capability 1: Semantic Log Spooler for >8KB tool outputs (fail-open, SHA-256 cached)."""
    raw_bytes = raw_text.encode("utf-8", errors="replace")
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    spool_str = str(spool_path) if spool_path is not None else ""

    if len(raw_bytes) <= threshold_bytes:
        s0 = _extract_s0_log_signals(raw_text)
        return {
            "engine": ENGINE_S0_DETERMINISTIC,
            "sha256": sha256,
            "spool_path": spool_str,
            "original_bytes": len(raw_bytes),
            "below_threshold": True,
            "cache_hit": False,
            "redacted": True,
            **s0,
        }

    # 1. Check in-memory and optional disk SHA-256 cache ($0 repeat cost).
    mem_hit = _SUMMARY_MEM_CACHE.get(sha256)
    if mem_hit is not None:
        out = dict(mem_hit)
        out["cache_hit"] = True
        if spool_str:
            out["spool_path"] = spool_str
        return out

    disk_cache_path: Path | None = None
    effective_cache_dir: Path | None
    if cache_dir is None:
        effective_cache_dir = _resolve_default_cache_dir(ops_dir)
    elif isinstance(cache_dir, str) and not cache_dir.strip():
        effective_cache_dir = None
    else:
        effective_cache_dir = Path(cache_dir)

    if effective_cache_dir is not None:
        disk_cache_path = effective_cache_dir / f"{sha256}.semantic.json"
        if disk_cache_path.is_file():
            try:
                cached = json.loads(disk_cache_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and "digest" in cached and "engine" in cached:
                    _SUMMARY_MEM_CACHE[sha256] = dict(cached)
                    out = dict(cached)
                    out["cache_hit"] = True
                    if spool_str:
                        out["spool_path"] = spool_str
                    return out
            except Exception:
                pass

    s0 = _extract_s0_log_signals(raw_text)
    resolved_key = resolve_openrouter_api_key(api_key)
    history_was_truncated = False
    if enabled and not is_embedded_llm_disabled() and resolved_key:
        redacted_body = redact_for_egress(raw_text)
        redacted_body, history_was_truncated = truncate_preserving_negations(
            redacted_body,
            20000,
            head_chars=10000,
            tail_chars=10000,
            marker="\n...[middle omitted]...\n",
        )
        sys_prompt = (
            "You are a terse engineering log distiller. Extract exact root failure, "
            "file:line references, failing test/command names, and a crisp <=8-line "
            "actionable digest. Output plain text lines only (<=8 lines)."
        )
        llm_text = _call_embedded_openrouter(
            redacted_body,
            system_prompt=sys_prompt,
            api_key=resolved_key,
            base_url=base_url,
            model=model,
            timeout_seconds=timeout_seconds,
            max_tokens=None,
            ops_dir=ops_dir,
            action="summarize_spooled_output",
        )
        if llm_text:
            llm_lines = [ln.strip() for ln in llm_text.splitlines() if ln.strip()][:8]
            result = {
                "engine": ENGINE_EMBEDDED_S2,
                "sha256": sha256,
                "spool_path": spool_str,
                "original_bytes": len(raw_bytes),
                "below_threshold": False,
                "cache_hit": False,
                "redacted": True,
                "history_was_truncated": history_was_truncated,
                "root_failure": s0["root_failure"] or (llm_lines[0] if llm_lines else ""),
                "file_line_refs": s0["file_line_refs"],
                "failing_targets": s0["failing_targets"],
                "lines": llm_lines,
                "digest": "\n".join(llm_lines),
            }
            _SUMMARY_MEM_CACHE[sha256] = dict(result)
            if disk_cache_path is not None:
                try:
                    disk_cache_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp_path = disk_cache_path.with_name(
                        f"{disk_cache_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
                    )
                    tmp_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
                    os.replace(tmp_path, disk_cache_path)
                except OSError:
                    pass
            return result

    return {
        "engine": ENGINE_S0_DETERMINISTIC,
        "sha256": sha256,
        "spool_path": spool_str,
        "original_bytes": len(raw_bytes),
        "below_threshold": False,
        "cache_hit": False,
        "redacted": True,
        "history_was_truncated": history_was_truncated,
        **s0,
    }


def _clamp_words(text: str, max_words: int) -> str:
    words = text.split()
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words])


def synthesize_lane_briefing(
    raw_context: str,
    *,
    max_words: int = 150,
    compact_threshold_words: int = 24,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str = DEFAULT_OPENROUTER_MODEL,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    enabled: bool = True,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Capability 2: L0-L4 Pre-Dispatch Context Synthesizer (<=150 words, fail-open)."""
    cleaned = str(raw_context or "").strip()
    words = cleaned.split()
    if len(words) <= compact_threshold_words:
        return {
            "briefing": cleaned,
            "engine": ENGINE_S0_COMPACT,
            "word_count": len(words),
            "compressed": False,
        }

    resolved_key = resolve_openrouter_api_key(api_key)
    history_was_truncated = False
    if enabled and not is_embedded_llm_disabled() and resolved_key:
        redacted = redact_for_egress(cleaned)
        redacted, history_was_truncated = truncate_preserving_negations(
            redacted,
            16000,
            head_chars=16000,
            tail_chars=0,
            marker="\n...[truncated]...\n",
        )
        sys_prompt = (
            f"Compress this pre-dispatch engineering context (AST conflict cones, "
            f"Arrival Tablets, PPR memory scars, shift capsule) into a surgical "
            f"<={max_words}-word actionable briefing. Preserve exact file paths, "
            f"risk bands, and hard constraints."
        )
        llm_text = _call_embedded_openrouter(
            redacted,
            system_prompt=sys_prompt,
            api_key=resolved_key,
            base_url=base_url,
            model=model,
            timeout_seconds=timeout_seconds,
            max_tokens=None,
            ops_dir=ops_dir,
            action="synthesize_lane_briefing",
        )
        if llm_text:
            clamped = _clamp_words(llm_text, max_words)
            return {
                "briefing": clamped,
                "engine": ENGINE_EMBEDDED_S2,
                "word_count": len(clamped.split()),
                "compressed": True,
                "history_was_truncated": history_was_truncated,
            }

    clamped = _clamp_words(redact_for_egress(cleaned), max_words)
    return {
        "briefing": clamped,
        "engine": ENGINE_S0_COMPACT,
        "word_count": len(clamped.split()),
        "compressed": True,
    }


def distill_trace_candidates(
    traces: Sequence[Mapping[str, Any] | str],
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str = DEFAULT_OPENROUTER_MODEL,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    enabled: bool = True,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Capability 3: Read-only Stop/Sleep Trace Semantic Distiller.

    Emits structured candidate ``arrival_tablets`` and parameterized ``smartscripts``
    ready for Stage-4 sleep_engine/octopus_brain consumption (zero disk writes).
    """
    sanitized_items: list[str] = []
    for item in traces:
        if isinstance(item, Mapping):
            raw = json.dumps(dict(item), sort_keys=True, ensure_ascii=False, default=str)
        else:
            raw = str(item)
        sanitized = redact_for_egress(raw).strip()
        if sanitized:
            sanitized_items.append(sanitized[:1200])

    resolved_key = resolve_openrouter_api_key(api_key)
    if sanitized_items and enabled and not is_embedded_llm_disabled() and resolved_key:
        sys_prompt = (
            "Distill sanitized session traces into strict JSON with two keys: "
            "'arrival_tablets' (list of {title, lesson, severity}) and "
            "'smartscripts' (list of {id, description, command_template}). "
            "Return JSON only."
        )
        llm_text = _call_embedded_openrouter(
            "\n---\n".join(sanitized_items[:20]),
            system_prompt=sys_prompt,
            api_key=resolved_key,
            base_url=base_url,
            model=model,
            timeout_seconds=timeout_seconds,
            max_tokens=None,
            ops_dir=ops_dir,
            action="distill_trace_candidates",
        )
        if llm_text:
            candidate_str = llm_text.strip()
            if candidate_str.startswith("```"):
                candidate_str = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", candidate_str).strip()
            try:
                parsed = json.loads(candidate_str)
                if isinstance(parsed, Mapping):
                    tablets = parsed.get("arrival_tablets")
                    scripts = parsed.get("smartscripts")
                    if isinstance(tablets, list) and isinstance(scripts, list):
                        return {
                            "schema_version": "trace_distill.v1",
                            "engine": ENGINE_EMBEDDED_S2,
                            "read_only": True,
                            "arrival_tablets": tablets,
                            "smartscripts": scripts,
                        }
            except (json.JSONDecodeError, ValueError):
                pass

    # Deterministic S0 candidate extraction (read-only).
    arrival_tablets: list[dict[str, Any]] = []
    smartscripts: list[dict[str, Any]] = []
    for idx, entry in enumerate(sanitized_items[:10], start=1):
        if _ROOT_FAILURE_RE.search(entry):
            arrival_tablets.append(
                {
                    "title": f"trace-scar-{idx}",
                    "lesson": entry.splitlines()[0][:200],
                    "severity": "medium",
                }
            )
        elif any(tok in entry.lower() for tok in ("pytest", "ruff", "cargo", "git ")):
            smartscripts.append(
                {
                    "id": f"candidate-script-{idx}",
                    "description": "Repeated verification/command candidate from trace",
                    "command_template": entry.splitlines()[0][:160],
                }
            )
    return {
        "schema_version": "trace_distill.v1",
        "engine": ENGINE_S0_DETERMINISTIC,
        "read_only": True,
        "arrival_tablets": arrival_tablets,
        "smartscripts": smartscripts,
    }


__all__ = [
    "DEFAULT_OPENROUTER_MODEL",
    "DEFAULT_OPENROUTER_URL",
    "DEFAULT_SPOOL_THRESHOLD_BYTES",
    "DEFAULT_TIMEOUT_SECONDS",
    "ENGINE_EMBEDDED_S2",
    "ENGINE_S0_COMPACT",
    "ENGINE_S0_DETERMINISTIC",
    "distill_trace_candidates",
    "extract_negations",
    "is_embedded_llm_disabled",
    "redact_for_egress",
    "resolve_openrouter_api_key",
    "summarize_spooled_output",
    "synthesize_lane_briefing",
    "truncate_preserving_negations",
]
