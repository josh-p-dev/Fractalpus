#!/usr/bin/env python3
"""Live runner for the #368 Rev-56 FOOM Crucible.

Integrates the pure-stdlib ``benchmarks.rev56_foom_crucible.live_arm_executor``
engine with Fractalpus organs:
  - OpenRouter live LLM client (``fractalpus.intel.openrouter_client``)
  - Budget tracking (``fractalpus.budget.ledger.BudgetLedger`` with in-process
    ``SpendGuard`` fallback so read-only environments never crash)
  - Hosted Jev System-1 check (``fractalpus.jev_adapter.ask_pack`` on
    ``jev-1.16.0``)
  - Native Blood System-0 health & structural check (``fractalpus self-test``)
  - Optional blind ``gpt-6.3-astra`` judge verification via ``codex`` CLI

Without ``--live``, runs fast offline preflight/dry-check validation with zero
USD spend. All receipts are recursively privacy-scrubbed and never expose API
keys, local user home paths, holdout challenge text, or holdout oracle text.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Callable, Mapping, Sequence
import importlib.machinery
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request
import uuid

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _ensure_repo_package(pkg_name: str, pkg_dir: Path) -> None:
    """Register a repo-local package in sys.modules if missing (no sys.path mutation)."""
    if pkg_name in sys.modules:
        return
    init_file = pkg_dir / "__init__.py"
    if init_file.is_file():
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            init_file,
            submodule_search_locations=[str(pkg_dir)],
        )
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            sys.modules[pkg_name] = mod
            spec.loader.exec_module(mod)
            return
    spec = importlib.machinery.ModuleSpec(pkg_name, loader=None, is_package=True)
    spec.submodule_search_locations = [str(pkg_dir)]
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod


try:
    from benchmarks.rev56_foom_crucible import runner as crucible_runner
    from benchmarks.rev56_foom_crucible.live_arm_executor import (
        BloodCheckResult,
        BudgetExceededError,
        DEFAULT_BEST_OF_N,
        DEFAULT_BUDGET_TOKENS_PER_CLUSTER,
        DEFAULT_DISCOVERY_TOKENS,
        DEFAULT_DISCOVERY_USD,
        DEFAULT_JEV_MODEL,
        DEFAULT_LLM_MODEL,
        JevCheckResult,
        LLMResponse,
        LiveArmClients,
        run_live_crucible,
    )
    from benchmarks.rev56_foom_crucible.split_seal import (
        HoldoutLeakError,
        final_holdout,
        holdout_seal_sha256,
        train_view,
    )
except ModuleNotFoundError:
    _ensure_repo_package("benchmarks", _REPO_ROOT / "benchmarks")
    _ensure_repo_package(
        "benchmarks.rev56_foom_crucible",
        _REPO_ROOT / "benchmarks" / "rev56_foom_crucible",
    )
    from benchmarks.rev56_foom_crucible import runner as crucible_runner
    from benchmarks.rev56_foom_crucible.live_arm_executor import (
        BloodCheckResult,
        BudgetExceededError,
        DEFAULT_BEST_OF_N,
        DEFAULT_BUDGET_TOKENS_PER_CLUSTER,
        DEFAULT_DISCOVERY_TOKENS,
        DEFAULT_DISCOVERY_USD,
        DEFAULT_JEV_MODEL,
        DEFAULT_LLM_MODEL,
        JevCheckResult,
        LLMResponse,
        LiveArmClients,
        run_live_crucible,
    )
    from benchmarks.rev56_foom_crucible.split_seal import (
        HoldoutLeakError,
        final_holdout,
        holdout_seal_sha256,
        train_view,
    )

try:
    from fractalpus.intel.openrouter_client import (
        OPENROUTER_ENDPOINT,
        OPENROUTER_REFERER,
        OPENROUTER_TITLE,
        estimate_openrouter_cost_usd,
        redact_egress_text,
        resolve_openrouter_key,
    )
except ModuleNotFoundError:
    _ensure_repo_package("fractalpus", _REPO_ROOT / "fractalpus")
    from fractalpus.intel.openrouter_client import (
        OPENROUTER_ENDPOINT,
        OPENROUTER_REFERER,
        OPENROUTER_TITLE,
        estimate_openrouter_cost_usd,
        redact_egress_text,
        resolve_openrouter_key,
    )

try:
    from fractalpus.budget.ledger import (
        BudgetLedger,
        BudgetLedgerError,
        InsufficientBudgetError,
    )
except ImportError:  # pragma: no cover - optional fallback in stripped installs
    BudgetLedger = None  # type: ignore[assignment,misc]
    BudgetLedgerError = Exception  # type: ignore[assignment,misc]
    InsufficientBudgetError = Exception  # type: ignore[assignment,misc]

def _load_local_module(mod_name: str, file_path: Path) -> Any:
    """Load a repo-local module directly by file path without mutating sys.path."""
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(mod_name, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {mod_name} from {file_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


try:
    from fractalpus.crucible_gen4.holdout_contamination_guard import (
        HoldoutContaminationError,
        verify_clean_holdout_preflight,
    )
    from fractalpus.crucible_gen4.holdout_24cluster_runner import (
        MatchedBudgetSpec,
        run_24cluster_5arm_crucible,
    )
except ImportError:  # pragma: no cover - worktree / non-editable fallback
    _gen4_dir = _REPO_ROOT / "fractalpus" / "crucible_gen4"
    _guard_file = _gen4_dir / "holdout_contamination_guard.py"
    _runner_file = _gen4_dir / "holdout_24cluster_runner.py"
    if _guard_file.is_file() and _runner_file.is_file():
        _guard_mod = _load_local_module(
            "fractalpus.crucible_gen4.holdout_contamination_guard",
            _guard_file,
        )
        _runner_mod = _load_local_module(
            "fractalpus.crucible_gen4.holdout_24cluster_runner",
            _runner_file,
        )
        HoldoutContaminationError = _guard_mod.HoldoutContaminationError
        verify_clean_holdout_preflight = _guard_mod.verify_clean_holdout_preflight
        MatchedBudgetSpec = _runner_mod.MatchedBudgetSpec
        run_24cluster_5arm_crucible = _runner_mod.run_24cluster_5arm_crucible
    else:
        HoldoutContaminationError = None  # type: ignore[assignment,misc]
        verify_clean_holdout_preflight = None  # type: ignore[assignment]
        MatchedBudgetSpec = None  # type: ignore[assignment,misc]
        run_24cluster_5arm_crucible = None  # type: ignore[assignment]

try:
    from fractalpus import jev_adapter as _jev_adapter
except ImportError:  # pragma: no cover - optional fallback in stripped installs
    _jev_adapter = None  # type: ignore[assignment]

BUDGET_SCOPE = "foom368_live_run"
DEFAULT_MAX_USD = 0.80
DEFAULT_RETRY_STATUSES = frozenset({429, 502, 503, 504})
DEFAULT_MAX_RETRIES = 4
DEFAULT_JEV_STATE_MAX_BYTES = 8000
DEFAULT_ASTRA_MODEL = "gpt-6.3-astra"
_SUBPROCESS_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_IGNORED_USERNAMES = frozenset({"user", "root", "admin", "runner", "system"})

_PRIVACY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Windows user home paths: C:\Users\<name> or C:/Users/<name> (any drive)
    (re.compile(r"(?i)[A-Z]:[\\/]Users[\\/][^\\/\s\"']+"), "<USER_HOME>"),
    # POSIX user home paths: /Users/<name>, /home/<name>
    (re.compile(r"/Users/[^/\s\"']+"), "<USER_HOME>"),
    (re.compile(r"/home/[^/\s\"']+"), "<USER_HOME>"),
    # Authorization Bearer tokens
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}"), "[REDACTED]"),
    # Common API key / token prefixes
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{12,}\b"), "[REDACTED]"),
    (re.compile(r"\bghp_[A-Za-z0-9]{12,}\b"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"), "[REDACTED]"),
    (re.compile(r"\bjev_[A-Za-z0-9_\-]{8,}\b"), "[REDACTED]"),
    (re.compile(r"\bxoxb-[A-Za-z0-9\-]{10,}\b"), "[REDACTED]"),
)

_SENSITIVE_SUMMARY_KEYS = frozenset(
    {
        "challenge",
        "challenges",
        "oracle",
        "oracles",
        "expected",
        "outputs",
        "cases",
        "inputs",
        "answer",
        "answers",
        "raw_prompt",
        "raw_response",
        "prompts",
        "responses",
        "spec",
        "specs",
        "observations",
    }
)

_BLOOD_PROBE_CACHE: dict[str, Any] | None = None
_BLOOD_PROBE_LOCK = threading.Lock()


def _username_patterns() -> list[re.Pattern[str]]:
    patterns: list[re.Pattern[str]] = []
    seen: set[str] = set()
    for env_name in ("USERNAME", "USER"):
        raw = os.environ.get(env_name, "").strip()
        if len(raw) < 3 or raw.lower() in _IGNORED_USERNAMES or raw in seen:
            continue
        seen.add(raw)
        escaped = re.escape(raw)
        # Match only as a standalone token or path segment boundary (case-sensitive).
        patterns.append(re.compile(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])"))
    return patterns


def _scrub_string(text: str, user_patterns: Sequence[re.Pattern[str]]) -> str:
    if not text:
        return text
    cleaned = text
    for pattern, replacement in _PRIVACY_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    for pattern in user_patterns:
        cleaned = pattern.sub("<USER>", cleaned)
    return cleaned


def scrub_privacy(obj: Any) -> Any:
    """Recursively redact user paths, usernames, and API keys/tokens in receipts."""
    user_patterns = _username_patterns()

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _scrub_string(node, user_patterns)
        if isinstance(node, dict):
            return {k: _walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, tuple):
            return tuple(_walk(item) for item in node)
        return node

    return _walk(obj)


def _redact_error_message(msg: str, api_key: str | None = None) -> str:
    cleaned = msg
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED]")
    cleaned = redact_egress_text(cleaned)
    return str(scrub_privacy(cleaned))


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    target = path.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=False, allow_nan=False) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _is_finite_nonneg_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
        and float(value) >= 0.0
    )


def _parse_retry_after_seconds(header_value: str | None) -> float | None:
    if not header_value:
        return None
    raw = header_value.strip()
    try:
        val = float(raw)
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0.0:
        return None
    return min(val, 60.0)


class SpendGuard:
    """Thread-safe in-process USD budget guard fallback."""

    def __init__(self, max_usd: float) -> None:
        self.max_usd = float(max_usd)
        self._lock = threading.Lock()
        self._spent_usd = 0.0
        self._reserved_usd = 0.0

    @property
    def spent_usd(self) -> float:
        with self._lock:
            return self._spent_usd

    def reserve(self, estimated_usd: float) -> float:
        est = max(0.0, float(estimated_usd))
        with self._lock:
            if self._spent_usd + self._reserved_usd + est > self.max_usd + 1e-12:
                raise BudgetExceededError(
                    f"In-process budget cap exceeded: spent={self._spent_usd:.6f}, "
                    f"reserved={self._reserved_usd:.6f}, requested={est:.6f}, "
                    f"cap={self.max_usd:.6f}"
                )
            self._reserved_usd += est
            return est

    def commit(self, reserved_usd: float, actual_usd: float) -> None:
        act = max(0.0, float(actual_usd))
        with self._lock:
            self._reserved_usd = max(0.0, self._reserved_usd - reserved_usd)
            self._spent_usd += act
            if self._spent_usd > self.max_usd + 1e-12:
                raise BudgetExceededError(
                    f"In-process budget cap exceeded on commit: "
                    f"spent={self._spent_usd:.6f}, cap={self.max_usd:.6f}"
                )

    def rollback(self, reserved_usd: float) -> None:
        with self._lock:
            self._reserved_usd = max(0.0, self._reserved_usd - reserved_usd)


def _open_budget_ledger(db_path: Path, max_usd: float) -> Any | None:
    if BudgetLedger is None:
        return None
    try:
        ledger = BudgetLedger(
            db_path,
            default_cap_usd=float(max_usd),
            seed_default_caps=True,
        )
        # Ensure scope exists without overwriting a tighter existing cap blindly.
        existing_caps = ledger.list_scope_caps()
        if BUDGET_SCOPE not in existing_caps:
            ledger.set_cap(BUDGET_SCOPE, float(max_usd))
        return ledger
    except (BudgetLedgerError, sqlite3.Error, OSError, PermissionError, ValueError):
        return None


def _estimate_request_usd(
    messages: Sequence[Mapping[str, Any]],
    *,
    model: str,
    max_tokens: int,
) -> float:
    approx_chars = sum(len(str(m.get("content", ""))) for m in messages)
    est_in = max(1, approx_chars // 4)
    est_out = max(64, int(max_tokens))
    est = estimate_openrouter_cost_usd(est_in, est_out, model=model, cache_hit=False)
    return float(est or 0.0)


_JEV_INPUT_USD_PER_M = 0.20
_JEV_OUTPUT_USD_PER_M = 0.60


def _estimate_jev_usd(input_tokens: int, output_tokens: int) -> float:
    in_tok = max(0, int(input_tokens))
    out_tok = max(0, int(output_tokens))
    return (
        (in_tok / 1_000_000.0) * _JEV_INPUT_USD_PER_M
        + (out_tok / 1_000_000.0) * _JEV_OUTPUT_USD_PER_M
    )


def _redact_messages_for_egress(
    messages: Sequence[Mapping[str, Any]] | str,
) -> list[dict[str, Any]]:
    if isinstance(messages, str):
        raw_list: Sequence[Mapping[str, Any]] = [{"role": "user", "content": messages}]
    else:
        raw_list = messages
    redacted: list[dict[str, Any]] = []
    for msg in raw_list:
        copied = dict(msg)
        content = copied.get("content")
        if isinstance(content, str):
            copied["content"] = redact_egress_text(content)
        redacted.append(copied)
    return redacted


def make_openrouter_caller(
    *,
    default_model: str = DEFAULT_LLM_MODEL,
    max_usd: float = DEFAULT_MAX_USD,
    budget_db_path: Path | None = None,
    timeout_s: float = 90.0,
    max_retries: int = DEFAULT_MAX_RETRIES,
    spend_guard: SpendGuard | None = None,
    ledger: Any | None = None,
) -> Callable[..., LLMResponse]:
    """Construct an OpenRouter chat-completions caller with adaptive retry & budget guard."""
    api_key = resolve_openrouter_key()
    if not api_key:
        raise RuntimeError(
            "OpenRouter API key not found (configure OPENROUTER_API_KEY, "
            ".ops/fractalpus.local.json, or ~/.fractalpus/secrets.json)"
        )

    ledger_path = (
        Path(budget_db_path)
        if budget_db_path is not None
        else (_REPO_ROOT / ".ops" / "budget.sqlite")
    )
    if ledger is None:
        ledger = _open_budget_ledger(ledger_path, max_usd)
    if spend_guard is None:
        spend_guard = SpendGuard(max_usd=max_usd)
    run_agent_id = f"foom368_{uuid.uuid4().hex[:12]}"

    def _call(
        user_prompt_or_messages: Sequence[Mapping[str, Any]] | str,
        *,
        system: str | None = None,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 2048,
        tag: str | None = None,
        timeout: float | None = None,
    ) -> LLMResponse:
        del tag  # accepted for live_arm_executor compatibility
        resolved_model = (model or default_model).strip()
        if isinstance(user_prompt_or_messages, str):
            raw_msgs: list[dict[str, Any]] = []
            if system:
                raw_msgs.append({"role": "system", "content": system})
            raw_msgs.append({"role": "user", "content": user_prompt_or_messages})
            outbound_messages = _redact_messages_for_egress(raw_msgs)
        else:
            raw_msgs = [dict(m) for m in user_prompt_or_messages]
            if system and not any(m.get("role") == "system" for m in raw_msgs):
                raw_msgs.insert(0, {"role": "system", "content": system})
            outbound_messages = _redact_messages_for_egress(raw_msgs)
        payload: dict[str, Any] = {
            "model": resolved_model,
            "messages": outbound_messages,
            "temperature": float(temperature),
            "max_tokens": int(max_tokens),
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        est_usd = _estimate_request_usd(
            outbound_messages,
            model=resolved_model,
            max_tokens=int(max_tokens),
        )

        # Dual guard: in-process run cap always applies; SQLite ledger records durably.
        local_reserved = spend_guard.reserve(est_usd)
        ledger_res_id: str | None = None
        eff_timeout = float(timeout_s if timeout is None else timeout)
        if ledger is not None:
            try:
                handle = ledger.reserve(
                    run_agent_id,
                    BUDGET_SCOPE,
                    est_usd,
                    lease_ttl_s=max(60.0, eff_timeout + 30.0),
                    cap_usd=float(max_usd),
                )
                ledger_res_id = handle.reservation_id
            except InsufficientBudgetError as exc:
                spend_guard.rollback(local_reserved)
                raise BudgetExceededError(
                    _redact_error_message(f"Budget ledger cap exceeded: {exc}", api_key)
                ) from None
            except (BudgetLedgerError, sqlite3.Error, OSError, PermissionError):
                # Fall back to in-process SpendGuard if DB becomes read-only or locked.
                ledger_res_id = None

        req_headers = {
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": OPENROUTER_REFERER,
            "X-Title": OPENROUTER_TITLE,
            "Content-Type": "application/json",
        }

        t0 = time.perf_counter()
        raw_resp: dict[str, Any] | None = None
        last_err: str | None = None

        try:
            for attempt in range(max_retries + 1):
                req = urllib_request.Request(
                    OPENROUTER_ENDPOINT,
                    data=body,
                    method="POST",
                    headers=req_headers,
                )
                try:
                    with urllib_request.urlopen(req, timeout=eff_timeout) as resp:
                        raw_text = resp.read().decode("utf-8")
                    decoded = json.loads(raw_text)
                    if not isinstance(decoded, dict):
                        raise ValueError("OpenRouter response was not a JSON object")
                    raw_resp = decoded
                    break
                except urllib_error.HTTPError as exc:
                    status = int(getattr(exc, "code", 0) or 0)
                    retry_after_hdr = (
                        exc.headers.get("Retry-After")
                        if getattr(exc, "headers", None) is not None
                        else None
                    )
                    last_err = f"OpenRouter HTTP {status}"
                    if status in DEFAULT_RETRY_STATUSES and attempt < max_retries:
                        retry_after = _parse_retry_after_seconds(retry_after_hdr)
                        if retry_after is not None:
                            delay = retry_after + random.uniform(0.05, 0.35)
                        else:
                            base = min(16.0, 0.75 * (2**attempt))
                            delay = base + random.uniform(0.0, 0.4 * base)
                        time.sleep(delay)
                        continue
                    raise RuntimeError(last_err) from None
                except (urllib_error.URLError, TimeoutError, OSError) as exc:
                    last_err = _redact_error_message(
                        f"OpenRouter transport error: {type(exc).__name__}: {exc}",
                        api_key,
                    )
                    if attempt < max_retries:
                        base = min(12.0, 0.6 * (2**attempt))
                        time.sleep(base + random.uniform(0.0, 0.35 * base))
                        continue
                    raise RuntimeError(last_err) from None
                except json.JSONDecodeError as exc:
                    raise RuntimeError(
                        _redact_error_message(
                            f"OpenRouter returned invalid JSON: {exc}", api_key
                        )
                    ) from None
        except BaseException:
            spend_guard.rollback(local_reserved)
            if ledger is not None and ledger_res_id is not None:
                try:
                    ledger.rollback(ledger_res_id, reason="request_failed")
                except Exception:
                    pass
            raise

        if raw_resp is None:
            spend_guard.rollback(local_reserved)
            if ledger is not None and ledger_res_id is not None:
                try:
                    ledger.rollback(ledger_res_id, reason="empty_response")
                except Exception:
                    pass
            raise RuntimeError(last_err or "OpenRouter request exhausted retries")

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        choices = raw_resp.get("choices") or []
        first_msg = (
            choices[0].get("message", {})
            if choices and isinstance(choices[0], dict)
            else {}
        )
        raw_content = first_msg.get("content")
        text = raw_content if isinstance(raw_content, str) else ""

        usage = raw_resp.get("usage")
        if not isinstance(usage, dict):
            spend_guard.rollback(local_reserved)
            if ledger is not None and ledger_res_id is not None:
                try:
                    ledger.rollback(ledger_res_id, reason="missing_usage")
                except Exception:
                    pass
            raise RuntimeError("missing usage metadata in live provider response")

        raw_pt = usage.get("prompt_tokens")
        raw_ct = usage.get("completion_tokens")
        raw_tt = usage.get("total_tokens")
        prompt_tokens = (
            int(raw_pt)
            if isinstance(raw_pt, int) and not isinstance(raw_pt, bool) and raw_pt >= 0
            else 0
        )
        completion_tokens = (
            int(raw_ct)
            if isinstance(raw_ct, int) and not isinstance(raw_ct, bool) and raw_ct >= 0
            else 0
        )
        total_tokens = (
            int(raw_tt)
            if isinstance(raw_tt, int) and not isinstance(raw_tt, bool) and raw_tt > 0
            else (prompt_tokens + completion_tokens)
        )
        if total_tokens <= 0:
            spend_guard.rollback(local_reserved)
            if ledger is not None and ledger_res_id is not None:
                try:
                    ledger.rollback(ledger_res_id, reason="missing_usage")
                except Exception:
                    pass
            raise RuntimeError("missing usage metadata in live provider response")

        raw_usage_cost = usage.get("cost")
        if _is_finite_nonneg_number(raw_usage_cost):
            cost_usd = float(raw_usage_cost)
        else:
            est_cost = estimate_openrouter_cost_usd(
                prompt_tokens,
                completion_tokens,
                model=resolved_model,
                cache_hit=False,
            )
            cost_usd = float(est_cost or 0.0)

        spend_guard.commit(local_reserved, cost_usd)
        if ledger is not None and ledger_res_id is not None:
            try:
                ledger.commit(ledger_res_id, cost_usd)
            except Exception:
                pass

        resp_model = str(raw_resp.get("model") or resolved_model)
        provider = str(raw_resp.get("provider") or "openrouter")

        return LLMResponse(
            text=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            model=resp_model,
            provider=provider,
        )

    return _call


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 16:
        return text[:limit]
    return text[: limit - 15] + "...[truncated]"


def _build_compact_jev_state(
    *,
    task: str,
    pillar: str,
    observations: Any,
    case_count: int,
    candidate_outputs: Sequence[Any],
    max_bytes: int = DEFAULT_JEV_STATE_MAX_BYTES,
) -> dict[str, Any]:
    obs_str = (
        observations
        if isinstance(observations, str)
        else json.dumps(observations, ensure_ascii=False, default=str)
    )
    sample_items = list(candidate_outputs)[:12]
    sample_str = json.dumps(sample_items, ensure_ascii=False, default=str)

    obs_limit = 3200
    sample_limit = 3200
    for _ in range(8):
        state: dict[str, Any] = {
            "task": _truncate_text(str(task), 400),
            "pillar": _truncate_text(str(pillar), 120),
            "observations": _truncate_text(obs_str, obs_limit),
            "case_count": int(case_count),
            "candidate_count": len(candidate_outputs),
            "candidate_sample": _truncate_text(sample_str, sample_limit),
        }
        encoded = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) < max_bytes:
            return state
        obs_limit = max(200, obs_limit // 2)
        sample_limit = max(200, sample_limit // 2)

    return {
        "task": _truncate_text(str(task), 200),
        "pillar": _truncate_text(str(pillar), 80),
        "observations": _truncate_text(obs_str, 200),
        "case_count": int(case_count),
        "candidate_count": len(candidate_outputs),
        "candidate_sample": _truncate_text(sample_str, 200),
    }


def _parse_jev_choice_decision(
    answer: Any,
    qid: str = "candidate_gut_check",
) -> tuple[str, float]:
    node: Any = None
    if isinstance(answer, Mapping) and "answers" in answer:
        inner = answer["answers"]
        if isinstance(inner, (Mapping, list)):
            answer = inner
    if isinstance(answer, Mapping):
        if qid in answer and isinstance(answer[qid], Mapping):
            node = answer[qid]
        elif "choice" in answer or "probabilities" in answer or "answer" in answer:
            node = answer
    elif isinstance(answer, list):
        for entry in answer:
            if isinstance(entry, Mapping) and str(entry.get("id", "")) == qid:
                node = entry
                break
        if node is None and answer and isinstance(answer[0], Mapping):
            node = answer[0]

    if not isinstance(node, Mapping):
        return "unavailable", 0.0

    probs = node.get("probabilities") if isinstance(node.get("probabilities"), Mapping) else {}
    raw_choice = node.get("choice", node.get("answer"))
    verdict = ""
    if isinstance(raw_choice, str) and raw_choice.strip():
        verdict = raw_choice.strip().lower()
    elif probs:
        best_opt = max(
            (
                (str(k).strip().lower(), float(v))
                for k, v in probs.items()
                if _is_finite_nonneg_number(v)
            ),
            key=lambda kv: kv[1],
            default=("", 0.0),
        )
        verdict = best_opt[0]

    if verdict not in {"accept", "revise", "reject"}:
        return "unavailable", 0.0

    conf = 0.0
    for k, v in probs.items():
        if str(k).strip().lower() == verdict and _is_finite_nonneg_number(v):
            conf = float(v)
            break
    if conf == 0.0 and _is_finite_nonneg_number(node.get("confidence")):
        conf = float(node["confidence"])
    return verdict, max(0.0, min(1.0, conf))


def make_jev_caller(
    *,
    model: str = DEFAULT_JEV_MODEL,
    max_usd: float = DEFAULT_MAX_USD,
    spend_guard: SpendGuard | None = None,
    ledger: Any | None = None,
    jev_adapter: Any | None = None,
) -> Callable[..., JevCheckResult]:
    """Construct a hosted Jev System-1 gut-check caller on ``jev-1.16.0``.

    Meters hosted Jev calls against the shared ``SpendGuard`` / ``BudgetLedger``
    and fails closed with ``BudgetExceededError`` when the USD cap is exceeded.
    When Jev is unavailable (missing API key, stripped install, or transport error),
    returns ``JevCheckResult(ok=True, confidence=1.0, verdict="unavailable", ...)``
    so callers do not spend extra LLM repair tokens while receipts honestly record
    ``verdict="unavailable"``.
    """
    eff_guard = spend_guard if spend_guard is not None else SpendGuard(max_usd=max_usd)
    adapter = _jev_adapter if jev_adapter is None else jev_adapter
    run_agent_id = f"foom368_jev_{uuid.uuid4().hex[:12]}"

    def _unavailable(latency_ms: float = 0.0) -> JevCheckResult:
        return JevCheckResult(
            ok=True,
            confidence=1.0,
            verdict="unavailable",
            latency_ms=latency_ms,
            model=model,
            call_id=None,
        )

    def _call(
        challenge: Mapping[str, Any],
        candidate_outputs: Sequence[Any] | None = (),
        *,
        raw_text: str = "",
        pillar: str = "",
        tag: str = "",
    ) -> JevCheckResult:
        del raw_text  # compact state omits raw full text to stay < 8KB
        if adapter is None:
            return _unavailable()
        try:
            configured = bool(adapter.is_configured())
        except Exception:
            configured = False
        if not configured:
            return _unavailable()

        task_label = str(
            challenge.get("task")
            or challenge.get("name")
            or challenge.get("id")
            or tag
            or "unknown"
        )
        eff_pillar = str(pillar or challenge.get("pillar") or "")
        observations = challenge.get("observations", "")
        cases = challenge.get("cases", challenge.get("inputs", ()))
        case_count = len(cases) if isinstance(cases, (list, tuple)) else 0
        outputs_seq: Sequence[Any] = (
            candidate_outputs if isinstance(candidate_outputs, (list, tuple)) else ()
        )

        state = _build_compact_jev_state(
            task=task_label,
            pillar=eff_pillar,
            observations=observations,
            case_count=case_count,
            candidate_outputs=outputs_seq,
        )
        questions = [
            {
                "id": "candidate_gut_check",
                "type": "choice",
                "permuted": True,
                "instructions": (
                    "Evaluate whether the candidate outputs match the task format, "
                    "length, types, and observed rules."
                ),
                "criteria": {
                    "accept": (
                        "Candidate outputs match the task format, length, types, "
                        "and observed rules."
                    ),
                    "revise": (
                        "Candidate outputs have plausible format but likely contain "
                        "a boundary, rounding, or state-transition mistake."
                    ),
                    "reject": (
                        "Candidate outputs violate required schema, count, or core "
                        "task constraints."
                    ),
                },
            }
        ]

        est_in = max(
            64,
            len(json.dumps(state, ensure_ascii=False, separators=(",", ":"))) // 4 + 128,
        )
        est_out = 128
        est_usd = _estimate_jev_usd(est_in, est_out)
        local_reserved = eff_guard.reserve(est_usd)
        ledger_res_id: str | None = None
        if ledger is not None:
            try:
                handle = ledger.reserve(
                    run_agent_id,
                    BUDGET_SCOPE,
                    est_usd,
                    lease_ttl_s=90.0,
                    cap_usd=float(eff_guard.max_usd),
                )
                ledger_res_id = handle.reservation_id
            except InsufficientBudgetError:
                eff_guard.rollback(local_reserved)
                raise BudgetExceededError("Budget ledger cap exceeded for Jev call") from None
            except (BudgetLedgerError, sqlite3.Error, OSError, PermissionError):
                ledger_res_id = None

        t0 = time.perf_counter()
        try:
            decision = adapter.ask_pack(
                state,
                questions,
                model=model,
                caller_scope="benchmarks.rev56_foom_crucible.jev_check",
                emit_receipt=True,
            )
        except BudgetExceededError:
            eff_guard.rollback(local_reserved)
            if ledger is not None and ledger_res_id is not None:
                try:
                    ledger.rollback(ledger_res_id, reason="budget_exceeded")
                except Exception:
                    pass
            raise
        except Exception:
            eff_guard.rollback(local_reserved)
            if ledger is not None and ledger_res_id is not None:
                try:
                    ledger.rollback(ledger_res_id, reason="jev_request_failed")
                except Exception:
                    pass
            return _unavailable(latency_ms=round((time.perf_counter() - t0) * 1000.0, 3))

        latency_ms = float(getattr(decision, "latency_ms", 0.0) or 0.0)
        if latency_ms <= 0.0:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        usage_obj = getattr(decision, "usage", None)
        usage_map = usage_obj if isinstance(usage_obj, Mapping) else {}
        raw_in = getattr(decision, "input_tokens", None)
        if raw_in is None:
            raw_in = usage_map.get("input_tokens", usage_map.get("prompt_tokens"))
        raw_out = getattr(decision, "output_tokens", None)
        if raw_out is None:
            raw_out = usage_map.get("output_tokens", usage_map.get("completion_tokens"))
        actual_in = (
            int(raw_in)
            if isinstance(raw_in, int) and not isinstance(raw_in, bool) and raw_in > 0
            else est_in
        )
        actual_out = (
            int(raw_out)
            if isinstance(raw_out, int) and not isinstance(raw_out, bool) and raw_out > 0
            else est_out
        )
        raw_cost = getattr(decision, "cost_usd", None)
        if raw_cost is None:
            raw_cost = usage_map.get("cost_usd", usage_map.get("cost"))
        actual_usd = (
            float(raw_cost)
            if _is_finite_nonneg_number(raw_cost) and float(raw_cost) > 0.0
            else _estimate_jev_usd(actual_in, actual_out)
        )

        eff_guard.commit(local_reserved, actual_usd)
        if ledger is not None and ledger_res_id is not None:
            try:
                ledger.commit(ledger_res_id, actual_usd)
            except Exception:
                pass

        status = str(getattr(decision, "status", "") or "")
        ans_model = str(
            getattr(decision, "answered_model", None)
            or getattr(decision, "requested_model", None)
            or model
        )
        call_id = getattr(decision, "call_id", None)

        if status != "ok":
            return JevCheckResult(
                ok=True,
                confidence=1.0,
                verdict="unavailable",
                latency_ms=latency_ms,
                model=ans_model,
                call_id=call_id,
                cost_usd=actual_usd,
                total_tokens=actual_in + actual_out,
            )

        verdict, confidence = _parse_jev_choice_decision(getattr(decision, "answer", None))
        if verdict == "unavailable":
            return JevCheckResult(
                ok=True,
                confidence=1.0,
                verdict="unavailable",
                latency_ms=latency_ms,
                model=ans_model,
                call_id=call_id,
                cost_usd=actual_usd,
                total_tokens=actual_in + actual_out,
            )

        ok = status == "ok" and verdict == "accept"
        return JevCheckResult(
            ok=ok,
            confidence=confidence,
            verdict=verdict,
            latency_ms=latency_ms,
            model=ans_model,
            call_id=call_id,
            cost_usd=actual_usd,
            total_tokens=actual_in + actual_out,
        )

    return _call


def probe_blood_binary(*, force_refresh: bool = False) -> dict[str, Any]:
    """Probe the installed ``fractalpus`` binary via ``--version`` once per process."""
    global _BLOOD_PROBE_CACHE
    with _BLOOD_PROBE_LOCK:
        if _BLOOD_PROBE_CACHE is not None and not force_refresh:
            return dict(_BLOOD_PROBE_CACHE)

        binary = shutil.which("fractalpus")
        if not binary:
            result = {
                "present": False,
                "ok": False,
                "details": "fractalpus binary not found on PATH",
                "latency_ms": 0.0,
            }
            _BLOOD_PROBE_CACHE = result
            return dict(result)

        t0 = time.perf_counter()
        try:
            kwargs: dict[str, Any] = {}
            if _SUBPROCESS_NO_WINDOW:
                kwargs["creationflags"] = _SUBPROCESS_NO_WINDOW
            proc = subprocess.run(
                [binary, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                **kwargs,
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            stdout = (proc.stdout or "").strip()
            ok = proc.returncode == 0
            details = _truncate_text(stdout, 160) if stdout else f"returncode={proc.returncode}"
            result = {
                "present": True,
                "ok": ok,
                "details": str(scrub_privacy(details)),
                "latency_ms": latency_ms,
            }
        except (OSError, subprocess.SubprocessError) as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            result = {
                "present": True,
                "ok": False,
                "details": str(scrub_privacy(f"{type(exc).__name__}: {exc}")),
                "latency_ms": latency_ms,
            }

        _BLOOD_PROBE_CACHE = result
        return dict(result)


def make_blood_caller() -> Callable[..., BloodCheckResult]:
    """Construct a cached native Blood S0 + fast structural sanity checker."""

    def _call(
        challenge: Mapping[str, Any],
        candidate_outputs: Sequence[Any] | None,
        *,
        raw_text: str = "",
        pillar: str = "",
    ) -> BloodCheckResult:
        del raw_text, pillar
        t0 = time.perf_counter()
        probe = probe_blood_binary()
        cases = challenge.get("cases", challenge.get("inputs", ())) if isinstance(challenge, Mapping) else ()
        expected_count = len(cases) if isinstance(cases, (list, tuple)) else 0
        problems: list[str] = []
        checks_passed = 0

        if not isinstance(candidate_outputs, (list, tuple)):
            problems.append("candidate_outputs must be a sequence")
        elif len(candidate_outputs) != expected_count:
            problems.append(
                f"length mismatch: got {len(candidate_outputs)}, expected {expected_count}"
            )
        else:
            checks_passed += 1

        try:
            json.dumps(candidate_outputs, allow_nan=False)
            checks_passed += 1
        except (TypeError, ValueError) as exc:
            problems.append(f"non-finite or non-JSON outputs: {exc}")

        struct_ok = not problems
        native_ok = bool(probe.get("ok")) if probe.get("present") else False
        if probe.get("present") and native_ok:
            checks_passed += 1
        # Candidate validity is governed by structural checks so an unrelated CLI
        # probe failure never triggers bogus LLM repair passes; binary status is
        # recorded honestly in ``details``.
        ok = struct_ok

        detail_parts: list[str] = []
        if probe.get("present"):
            detail_parts.append(f"blood_binary={'ok' if probe.get('ok') else 'fail'} ({probe.get('details')})")
        else:
            detail_parts.append("blood_binary=absent")
        if problems:
            detail_parts.append("; ".join(problems))
        else:
            detail_parts.append("structure=ok")

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return BloodCheckResult(
            ok=ok,
            checks_passed=checks_passed,
            latency_ms=latency_ms,
            details="; ".join(detail_parts),
        )

    return _call


def _sanitize_for_blind_judge(obj: Any) -> Any:
    """Strip any challenge/oracle/raw content before sending summary to blind judge."""
    if isinstance(obj, dict):
        return {
            k: _sanitize_for_blind_judge(v)
            for k, v in obj.items()
            if str(k).lower() not in _SENSITIVE_SUMMARY_KEYS
        }
    if isinstance(obj, list):
        return [_sanitize_for_blind_judge(item) for item in obj]
    if isinstance(obj, tuple):
        return [_sanitize_for_blind_judge(item) for item in obj]
    return obj


def make_astra_judge_caller(
    *,
    model: str = DEFAULT_ASTRA_MODEL,
    timeout_s: float = 90.0,
) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    """Construct an optional blind ``gpt-6.3-astra`` judge using the ``codex`` CLI."""

    def _judge(summary: Mapping[str, Any]) -> dict[str, Any]:
        codex_bin = shutil.which("codex")
        if not codex_bin:
            return {"status": "unavailable", "reason": "codex CLI not found"}

        safe_summary = scrub_privacy(_sanitize_for_blind_judge(dict(summary)))
        prompt = (
            "You are a blind methodological verifier auditing a privacy-scrubbed "
            "summary receipt for the #368 FOOM Crucible. Return a concise JSON object "
            'with keys {"verdict_check": "consistent"|"flagged", "notes": "..."}. '
            "Do not request or infer hidden holdout challenge text.\n\n"
            f"SUMMARY_JSON:\n{json.dumps(safe_summary, indent=2, sort_keys=True, allow_nan=False)}\n"
        )

        t0 = time.perf_counter()
        try:
            kwargs: dict[str, Any] = {}
            if _SUBPROCESS_NO_WINDOW:
                kwargs["creationflags"] = _SUBPROCESS_NO_WINDOW
            proc = subprocess.run(
                [codex_bin, "exec", "--model", model, "-s", "read-only", "-"],
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                **kwargs,
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            if proc.returncode != 0:
                err = _truncate_text((proc.stderr or proc.stdout or "").strip(), 400)
                return scrub_privacy(
                    {
                        "status": "error",
                        "model": model,
                        "returncode": proc.returncode,
                        "latency_ms": latency_ms,
                        "error": err or f"codex exited with code {proc.returncode}",
                    }
                )
            output_text = _truncate_text((proc.stdout or "").strip(), 2000)
            return scrub_privacy(
                {
                    "status": "ok",
                    "model": model,
                    "latency_ms": latency_ms,
                    "output": output_text,
                }
            )
        except (OSError, subprocess.SubprocessError) as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return scrub_privacy(
                {
                    "status": "error",
                    "model": model,
                    "latency_ms": latency_ms,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )

    return _judge


def _collect_organ_readiness() -> dict[str, Any]:
    try:
        openrouter_key_present = bool(resolve_openrouter_key())
    except Exception:
        openrouter_key_present = False

    jev_module_available = _jev_adapter is not None
    fractalpus_binary_present = shutil.which("fractalpus") is not None
    codex_cli_present = shutil.which("codex") is not None

    organs: dict[str, Any] = {
        "openrouter_key_present": openrouter_key_present,
        "jev_module_available": jev_module_available,
        "fractalpus_binary_present": fractalpus_binary_present,
        "codex_cli_present": codex_cli_present,
    }
    if fractalpus_binary_present:
        probe = probe_blood_binary()
        organs["blood_self_test_ok"] = bool(probe.get("ok"))
    return organs


_PYTHON_FENCE_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


def _extract_python_code(text: str) -> str:
    """Extract code from the first markdown code fence, or return stripped text."""
    raw = text if isinstance(text, str) else str(text or "")
    match = _PYTHON_FENCE_RE.search(raw)
    if match:
        return match.group(1).strip()
    return raw.strip()


def _rev56_view_to_fingerprint_clusters(view: Any) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for cid in view.cluster_ids:
        spec = view.spec(cid)
        items.append(
            {
                "cluster_id": str(spec.get("id", cid)),
                "task_id": str(spec.get("id", cid)),
                "task_prompt": str(spec.get("task", "")),
            }
        )
    return items


def _score_candidate_ast(code: str, entry_point: str) -> tuple[bool, int]:
    """Independent non-holdout AST check: valid syntax, defines entry_point, non-stub."""
    if not isinstance(code, str) or not code.strip():
        return False, 0
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False, 0

    fn_node: ast.FunctionDef | None = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == entry_point:
            fn_node = node
            break
    if fn_node is None:
        return False, 1

    # Check whether the function body is a trivial stub (pass / ... / return None).
    stmts = [
        s
        for s in fn_node.body
        if not (
            isinstance(s, ast.Expr)
            and isinstance(s.value, ast.Constant)
            and isinstance(s.value.value, str)
        )
    ]
    is_stub = False
    if not stmts:
        is_stub = True
    elif len(stmts) == 1:
        only = stmts[0]
        if isinstance(only, ast.Pass):
            is_stub = True
        elif isinstance(only, ast.Expr) and isinstance(only.value, ast.Constant) and only.value.value is Ellipsis:
            is_stub = True
        elif isinstance(only, ast.Return) and (
            only.value is None
            or (isinstance(only.value, ast.Constant) and only.value.value is None)
        ):
            is_stub = True

    if is_stub:
        return False, 2
    return True, 3 + min(len(stmts), 10)


def _make_gen4_live_arm_executor(
    *,
    call_llm: Callable[..., LLMResponse],
    call_jev: Callable[..., JevCheckResult],
    call_blood: Callable[..., BloodCheckResult],
    best_of_n: int = DEFAULT_BEST_OF_N,
) -> Callable[[Any, str, Any], dict[str, Any]]:
    """Build a live Gen-4 5-arm executor backed by OpenRouter, Jev, and Blood."""
    eff_best_of_n = max(1, int(best_of_n))

    def _executor(cluster: Any, arm_name: str, budget_spec: Any) -> dict[str, Any]:
        entry_point = str(getattr(cluster, "entry_point", "solve_cluster"))
        task_prompt = str(getattr(cluster, "task_prompt", ""))
        prompt_parts: list[str] = [
            f"Implement Python function `{entry_point}` for the task below. "
            "Return only valid Python code using pure Python and standard-library "
            "modules (typing, math, re, collections, itertools, functools, heapq, "
            "bisect, string, operator, dataclasses, enum, fractions, decimal, statistics).",
            f"Task:\n{task_prompt}",
        ]
        if arm_name in ("arm_b_rsi_scars", "arm_c_slim_tablet", "arm_d_bon_mav_jev"):
            scars = getattr(cluster, "causal_scars", ()) or ()
            if scars:
                scar_lines = [
                    f"- {getattr(s, 'scar_id', 'scar')}: "
                    f"{_truncate_text(str(getattr(s, 'summary', s)), 160)}"
                    for s in list(scars)[:3]
                ]
                prompt_parts.append("Prior failure lessons:\n" + "\n".join(scar_lines))
        if arm_name in ("arm_c_slim_tablet", "arm_d_bon_mav_jev"):
            raw_tablet = getattr(cluster, "raw_tablet", "")
            if raw_tablet:
                tablet_str = str(raw_tablet)
                # Compress tablet by stripping noisy telemetry/filler lines before truncation.
                kept_lines = [
                    ln
                    for ln in tablet_str.splitlines()
                    if ln.strip()
                    and not ln.strip().startswith(("[telemetry]", "telemetry:", "DEBUG:", "TRACE:"))
                ]
                slim_tablet = "\n".join(kept_lines) if kept_lines else tablet_str
                prompt_parts.append(
                    "Slim context tablet:\n"
                    + _truncate_text(slim_tablet, 1400)
                )

        prompt = "\n\n".join(prompt_parts)
        max_out = min(2048, int(budget_spec.token_budget_per_cluster))
        t0 = time.perf_counter()

        resp = call_llm(prompt, model=budget_spec.model_id, max_tokens=max_out)
        total_tokens = int(getattr(resp, "total_tokens", 0) or 0)
        returned_model = str(getattr(resp, "model", "") or "").strip()
        returned_provider = str(getattr(resp, "provider", "") or "").strip().lower()
        output_text = _extract_python_code(str(getattr(resp, "text", "") or ""))
        observed_models: list[str] = [returned_model]
        observed_providers: list[str] = [returned_provider]

        jev_verified = True
        if arm_name == "arm_d_bon_mav_jev":
            pillar = str(getattr(cluster, "pillar", ""))

            def _verify_candidate(cand_code: str) -> tuple[bool, int, str, bool]:
                nonlocal total_tokens
                ast_ok, ast_rank = _score_candidate_ast(cand_code, entry_point)
                cand_challenge: dict[str, Any] = {
                    "id": str(getattr(cluster, "cluster_id", "")),
                    "task": task_prompt,
                    "pillar": pillar,
                    "candidate_code": _truncate_text(cand_code, 1600),
                    "observations": (
                        f"Candidate `{entry_point}` (ast_ok={ast_ok}, ast_rank={ast_rank}):\n"
                        + _truncate_text(cand_code, 1200)
                    ),
                    "cases": (entry_point,),
                }
                cand_outputs = (cand_code,)
                blood_res = call_blood(
                    cand_challenge,
                    cand_outputs,
                    raw_text=cand_code,
                    pillar=pillar,
                )
                jev_res = call_jev(
                    cand_challenge,
                    cand_outputs,
                    raw_text=cand_code,
                    pillar=pillar,
                    tag=f"{getattr(cluster, 'cluster_id', '')}:{arm_name}",
                )
                jev_tokens = getattr(jev_res, "total_tokens", None)
                if isinstance(jev_tokens, int) and not isinstance(jev_tokens, bool) and jev_tokens > 0:
                    total_tokens += jev_tokens
                blood_ok = bool(getattr(blood_res, "ok", False))
                jev_verdict = str(getattr(jev_res, "verdict", "") or "").strip().lower()
                jev_available = jev_verdict not in ("", "unavailable", "skipped", "error", "stub")
                jev_ok = bool(getattr(jev_res, "ok", False)) and jev_available and jev_verdict != "reject"
                all_ok = ast_ok and blood_ok and jev_ok
                rank = (100 if all_ok else 0) + (30 if blood_ok else 0) + (30 if jev_ok else 0) + ast_rank
                feedback = (
                    f"ast_ok={ast_ok}, blood_ok={blood_ok} ({getattr(blood_res, 'details', '')}), "
                    f"jev_ok={jev_ok} (verdict={jev_verdict})"
                )
                return all_ok, rank, feedback, jev_available

            best_ok, best_rank, feedback, jev_avail = _verify_candidate(output_text)
            if not jev_avail:
                jev_verified = False
            remaining_tokens = int(budget_spec.token_budget_per_cluster) - total_tokens
            repair_prompt = (
                f"{prompt}\n\n"
                f"Previous candidate failed verification ({feedback}).\n"
                f"Previous code:\n```python\n{output_text}\n```\n"
                f"Fix all issues and return a complete, working `{entry_point}` implementation."
            )
            est_repair_prompt_tokens = max(64, len(repair_prompt) // 4)
            if not best_ok and remaining_tokens > est_repair_prompt_tokens + 16:
                resp_fix = call_llm(
                    repair_prompt,
                    model=budget_spec.model_id,
                    max_tokens=min(2048, remaining_tokens - est_repair_prompt_tokens),
                )
                total_tokens += int(getattr(resp_fix, "total_tokens", 0) or 0)
                observed_models.append(str(getattr(resp_fix, "model", "") or "").strip())
                observed_providers.append(
                    str(getattr(resp_fix, "provider", "") or "").strip().lower()
                )
                cand_fix = _extract_python_code(str(getattr(resp_fix, "text", "") or ""))
                fix_ok, fix_rank, _, fix_jev_avail = _verify_candidate(cand_fix)
                if not fix_jev_avail:
                    jev_verified = False
                if fix_rank > best_rank or (fix_ok and not best_ok):
                    output_text = cand_fix
        elif arm_name == "arm_e_matched_best_of_n":
            best_ok, best_rank = _score_candidate_ast(output_text, entry_point)
            est_prompt_tokens = max(64, len(prompt) // 4)
            for attempt_idx in range(1, eff_best_of_n):
                remaining_tokens = int(budget_spec.token_budget_per_cluster) - total_tokens
                if remaining_tokens <= est_prompt_tokens + 16:
                    break
                diverse_prompt = (
                    f"{prompt}\n\n"
                    f"Attempt {attempt_idx + 1}/{eff_best_of_n}: provide an independent, "
                    "clean alternative implementation."
                )
                resp_n = call_llm(
                    diverse_prompt,
                    model=budget_spec.model_id,
                    max_tokens=min(2048, remaining_tokens - est_prompt_tokens),
                )
                total_tokens += int(getattr(resp_n, "total_tokens", 0) or 0)
                observed_models.append(str(getattr(resp_n, "model", "") or "").strip())
                observed_providers.append(
                    str(getattr(resp_n, "provider", "") or "").strip().lower()
                )
                cand_n = _extract_python_code(str(getattr(resp_n, "text", "") or ""))
                cand_ok, cand_rank = _score_candidate_ast(cand_n, entry_point)
                if cand_rank > best_rank or (cand_ok and not best_ok):
                    output_text = cand_n
                    best_ok = cand_ok
                    best_rank = cand_rank

        # Validate every generation's actual returned model identity.
        reported_model = observed_models[0]
        for obs_m in observed_models:
            if obs_m != budget_spec.model_id:
                reported_model = obs_m
                break

        is_synthetic_provider = (not jev_verified) or any(
            (not p) or p in ("mock", "synthetic", "offline", "fixture", "stub")
            for p in observed_providers
        )
        provenance = "synthetic" if is_synthetic_provider else "live_execution"

        elapsed = time.perf_counter() - t0
        return {
            "model_id": reported_model,
            "output_text": output_text,
            "tokens_used": total_tokens,
            "wall_clock_s": round(elapsed, 6),
            "provenance": provenance,
        }

    return _executor


def _validate_offline_fixtures(view: Any) -> int:
    verified = 0
    for cid in view.cluster_ids:
        spec = view.spec(cid)
        challenge, expected = crucible_runner._task(spec, live=False)
        outputs = expected.get("outputs")
        cases = challenge.get("cases", challenge.get("inputs"))
        if not outputs or not isinstance(cases, (list, tuple)) or len(outputs) != len(cases):
            raise ValueError("fixture validation failed")
        verified += 1
    return verified


def _positive_int(raw: str) -> int:
    val = int(raw)
    if val < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return val


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--mode",
        required=True,
        choices=("preflight", "train", "holdout", "offline", "live"),
        help="Evaluation phase to run.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Run live OpenRouter + hosted jev-1.16.0 + native Blood S0 checks.",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_LLM_MODEL,
        help="OpenRouter model identifier (default: %(default)s).",
    )
    parser.add_argument(
        "--max-usd",
        type=float,
        default=DEFAULT_MAX_USD,
        help="Maximum USD spend guard for this run (default: %(default)s).",
    )
    parser.add_argument(
        "--holdout-seal",
        default=None,
        help="Expected holdout seal SHA-256 (required for --mode holdout).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Write JSON receipt atomically to this path.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON receipt to stdout.",
    )
    parser.add_argument(
        "--with-astra-judge",
        action="store_true",
        help="Run optional blind gpt-6.3-astra verification when --live and codex CLI is present.",
    )
    parser.add_argument(
        "--concurrency",
        type=_positive_int,
        default=None,
        help="Optional positive integer concurrency hint.",
    )
    parser.add_argument(
        "--best-of-n",
        type=_positive_int,
        default=DEFAULT_BEST_OF_N,
        help="Best-of-N attempt count for arm E (default: %(default)s).",
    )
    parser.add_argument(
        "--budget-tokens",
        type=_positive_int,
        default=DEFAULT_BUDGET_TOKENS_PER_CLUSTER,
        help="Per-cluster token budget (default: %(default)s).",
    )
    parser.add_argument(
        "--discovery-tokens",
        type=_positive_int,
        default=DEFAULT_DISCOVERY_TOKENS,
        help="Discovery token charge applied to arm B (default: %(default)s).",
    )
    parser.add_argument(
        "--discovery-usd",
        type=float,
        default=DEFAULT_DISCOVERY_USD,
        help="Discovery USD cost charge applied to arm B (default: %(default)s).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=_REPO_ROOT,
        help="Repository root path for preflight scans and budget ledger (default: %(default)s).",
    )
    return parser


def _emit_receipt(receipt: Mapping[str, Any], *, out: Path | None, print_json: bool) -> None:
    scrubbed = scrub_privacy(dict(receipt))
    if out is not None:
        _atomic_write_json(out, scrubbed)
    if print_json or out is None:
        sys.stdout.write(json.dumps(scrubbed, indent=2, allow_nan=False) + "\n")
        sys.stdout.flush()


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if not math.isfinite(args.max_usd) or args.max_usd <= 0.0:
        err = {
            "mode": args.mode,
            "live": bool(args.live),
            "verdict": "INCONCLUSIVE",
            "error": "ValueError",
            "message": "--max-usd must be a finite positive number",
        }
        _emit_receipt(err, out=args.out, print_json=args.json)
        return 2

    if not math.isfinite(args.discovery_usd) or args.discovery_usd < 0.0:
        err = {
            "mode": args.mode,
            "live": bool(args.live),
            "verdict": "INCONCLUSIVE",
            "error": "ValueError",
            "message": "--discovery-usd must be a finite non-negative number",
        }
        _emit_receipt(err, out=args.out, print_json=args.json)
        return 2

    try:
        repo_root = args.repo_root
        seal = holdout_seal_sha256()

        if args.mode == "preflight":
            preflight_res = crucible_runner.run("preflight")
            organs = _collect_organ_readiness()
            receipt: dict[str, Any] = {
                "mode": "preflight",
                "live": False,
                "holdout_seal_sha256": preflight_res.get("holdout_seal_sha256", seal),
                "power": preflight_res.get("power"),
                "passed": bool(preflight_res.get("passed")),
                "train_count": preflight_res.get("train_count"),
                "holdout_count": preflight_res.get("holdout_count"),
                "organs": organs,
            }
            _emit_receipt(receipt, out=args.out, print_json=args.json)
            return 0 if receipt["passed"] else 1

        if args.mode == "offline":
            if run_24cluster_5arm_crucible is None:
                err = {
                    "mode": "offline",
                    "live": False,
                    "confirmatory_valid": False,
                    "verdict": "INCONCLUSIVE",
                    "error": "Holdout24ClusterRunnerUnavailable",
                }
                _emit_receipt(err, out=args.out, print_json=args.json)
                return 2
            budget = (
                MatchedBudgetSpec(token_budget_per_cluster=args.budget_tokens)
                if MatchedBudgetSpec is not None
                else None
            )
            receipt_obj = run_24cluster_5arm_crucible(
                mode="offline",
                repo_root=repo_root,
                holdout_seal=(args.holdout_seal.strip() if args.holdout_seal else None),
                budget_spec=budget,
            )
            _emit_receipt(receipt_obj.to_dict(), out=args.out, print_json=args.json)
            return 0

        if args.mode == "live":
            if not args.live:
                err = {
                    "mode": "live",
                    "live": False,
                    "confirmatory_valid": False,
                    "verdict": "INCONCLUSIVE",
                    "error": "LiveOptInRequired",
                    "message": "--mode live requires explicit --live opt-in (zero spend without --live)",
                }
                _emit_receipt(err, out=args.out, print_json=args.json)
                return 2
            if run_24cluster_5arm_crucible is None:
                err = {
                    "mode": "live",
                    "live": True,
                    "confirmatory_valid": False,
                    "verdict": "INCONCLUSIVE",
                    "error": "Holdout24ClusterRunnerUnavailable",
                }
                _emit_receipt(err, out=args.out, print_json=args.json)
                return 2
            if not resolve_openrouter_key():
                err = {
                    "mode": "live",
                    "live": True,
                    "confirmatory_valid": False,
                    "verdict": "INCONCLUSIVE",
                    "error": "OpenRouterKeyMissing",
                    "message": "OpenRouter API key is required for --mode live execution",
                }
                _emit_receipt(err, out=args.out, print_json=args.json)
                return 2
            budget = (
                MatchedBudgetSpec(
                    model_id=args.model,
                    token_budget_per_cluster=args.budget_tokens,
                )
                if MatchedBudgetSpec is not None
                else None
            )
            shared_spend_guard = SpendGuard(max_usd=args.max_usd)
            shared_ledger = _open_budget_ledger(
                repo_root / ".ops" / "budget.sqlite",
                args.max_usd,
            )
            call_llm = make_openrouter_caller(
                default_model=args.model,
                max_usd=args.max_usd,
                spend_guard=shared_spend_guard,
                ledger=shared_ledger,
            )
            call_jev = make_jev_caller(
                model=DEFAULT_JEV_MODEL,
                max_usd=args.max_usd,
                spend_guard=shared_spend_guard,
                ledger=shared_ledger,
            )
            call_blood = make_blood_caller()
            arm_executor = _make_gen4_live_arm_executor(
                call_llm=call_llm,
                call_jev=call_jev,
                call_blood=call_blood,
                best_of_n=args.best_of_n,
            )
            receipt_obj = run_24cluster_5arm_crucible(
                mode="live",
                repo_root=repo_root,
                holdout_seal=(args.holdout_seal.strip() if args.holdout_seal else None),
                budget_spec=budget,
                arm_executor=arm_executor,
            )
            _emit_receipt(receipt_obj.to_dict(), out=args.out, print_json=args.json)
            return 0

        if args.mode == "holdout":
            if not args.holdout_seal or args.holdout_seal.strip() != seal:
                raise HoldoutLeakError("missing or mismatched --holdout-seal")
            if verify_clean_holdout_preflight is None:
                err = {
                    "mode": "holdout",
                    "verdict": "INCONCLUSIVE",
                    "error": "ContaminationGuardUnavailable",
                }
                _emit_receipt(err, out=args.out, print_json=args.json)
                return 2
            rev56_holdout = final_holdout(args.holdout_seal.strip())
            verify_clean_holdout_preflight(
                repo_root,
                clusters=_rev56_view_to_fingerprint_clusters(rev56_holdout),
                holdout_seal=args.holdout_seal.strip(),
            )

        if not args.live:
            if args.mode == "train":
                count = _validate_offline_fixtures(train_view())
                receipt = {
                    "mode": "train",
                    "live": False,
                    "confirmatory_valid": False,
                    "verdict": "DRY_RUN_OK",
                    "verified_train_fixtures": count,
                    "holdout_seal_sha256": seal,
                }
                _emit_receipt(receipt, out=args.out, print_json=args.json)
                return 0

            # args.mode == "holdout" offline dry-check (seal already verified).
            count = _validate_offline_fixtures(final_holdout(args.holdout_seal.strip()))
            receipt = {
                "mode": "holdout",
                "live": False,
                "confirmatory_valid": False,
                "verdict": "DRY_RUN_OK",
                "verified_holdout_fixtures": count,
                "holdout_seal_sha256": seal,
            }
            _emit_receipt(receipt, out=args.out, print_json=args.json)
            return 0

        # Live execution for train or holdout.
        if not resolve_openrouter_key():
            err = {
                "mode": args.mode,
                "live": True,
                "verdict": "INCONCLUSIVE",
                "error": "OpenRouterKeyMissing",
                "message": "OpenRouter API key is required for --live execution",
                "holdout_seal_sha256": seal,
            }
            _emit_receipt(err, out=args.out, print_json=args.json)
            return 2

        shared_spend_guard = SpendGuard(max_usd=args.max_usd)
        shared_ledger = _open_budget_ledger(
            _REPO_ROOT / ".ops" / "budget.sqlite",
            args.max_usd,
        )
        clients = LiveArmClients(
            call_llm=make_openrouter_caller(
                default_model=args.model,
                max_usd=args.max_usd,
                spend_guard=shared_spend_guard,
                ledger=shared_ledger,
            ),
            call_jev=make_jev_caller(
                model=DEFAULT_JEV_MODEL,
                max_usd=args.max_usd,
                spend_guard=shared_spend_guard,
                ledger=shared_ledger,
            ),
            call_blood=make_blood_caller(),
            call_astra_judge=make_astra_judge_caller() if args.with_astra_judge else None,
        )

        raw_receipt = run_live_crucible(
            args.mode,
            clients,
            holdout_seal=(args.holdout_seal.strip() if args.holdout_seal else None),
            model=args.model,
            max_usd=args.max_usd,
            best_of_n=args.best_of_n,
            budget_tokens=args.budget_tokens,
            discovery_tokens=args.discovery_tokens,
            discovery_usd=args.discovery_usd,
            concurrency=args.concurrency,
        )
        receipt = dict(raw_receipt) if isinstance(raw_receipt, Mapping) else {"result": raw_receipt}
        receipt.setdefault("mode", args.mode)
        receipt.setdefault("live", True)
        receipt.setdefault("holdout_seal_sha256", seal)

        _emit_receipt(receipt, out=args.out, print_json=args.json)
        return 0

    except Exception as exc:
        if HoldoutContaminationError is not None and isinstance(exc, HoldoutContaminationError):
            err = {
                "mode": args.mode,
                "verdict": "CONTAMINATED",
                "error": "HoldoutContaminationError",
                "findings_count": len(exc.report.findings),
                "receipt_sha256": exc.report.receipt_sha256,
            }
            _emit_receipt(err, out=args.out, print_json=args.json)
            return 2
        err = {
            "mode": args.mode,
            "verdict": "INCONCLUSIVE",
            "error": type(exc).__name__,
        }
        _emit_receipt(err, out=args.out, print_json=args.json)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
