"""PostToolUse oversized output keep-filter and lossless SHA-256 disk spool.

When tool output exceeds ``DEFAULT_THRESHOLD_BYTES`` (4KB), writes the full
raw text to ``.ops/tool_spools/<sha256>.txt``, extracts deterministic receipts
(exit code, file paths, SHAs, PR URLs, failing assertions), runs a two-stage
Jev System-1 -> Fast LLM (gemini-helium-low) keep-filter reusing
``scripts/jev_tile_search.py``, returns a compact ~600B receipt card, and logs
free spool-reread Brier calibration labels to ``.ops/routing_ledger.jsonl``.
Pure Python 3.10+ standard library.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import inspect
import json
from pathlib import Path
import re
import sys
from typing import Any, Callable

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

try:
    from scripts import jev_tile_search
except ImportError:
    import jev_tile_search  # type: ignore[no-redef]

try:
    from scripts import jev_adapter
except ImportError:
    try:
        import jev_adapter  # type: ignore[no-redef]
    except ImportError:
        jev_adapter = None  # type: ignore[assignment]

try:
    from scripts import config_loader
except ImportError:
    try:
        import config_loader  # type: ignore[no-redef]
    except ImportError:
        config_loader = None  # type: ignore[assignment]

DEFAULT_THRESHOLD_BYTES = 4096
DEFAULT_SPOOL_DIR = Path(".ops") / "tool_spools"
DEFAULT_LEDGER_PATH = Path(".ops") / "routing_ledger.jsonl"
DEFAULT_KEEP_CRITERIA = (
    "failure_root_cause",
    "binding_decision_or_sha",
    "is_dead_end_noise",
    "security_or_secret_risk",
)
TARGET_CARD_MAX_BYTES = 650

_EXIT_CODE_RE = re.compile(
    r"(?:exit\s+code[:\s]+|exited\s+with\s+code\s+|returncode=)(\d+)",
    re.IGNORECASE,
)
_FILE_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\[^\s\"'<>|]+|[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,8})"
)
_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
_PR_URL_RE = re.compile(r"https://github\.com/[^\s/]+/[^\s/]+/pull/\d+")
_FAILING_LINE_RE = re.compile(
    r"(?:AssertionError|FAILED\s+|ERROR:|Traceback \(most recent call last\)|^E\s{2,})",
)
_SECRET_HINT_RE = re.compile(
    r"(?:BEGIN [A-Z ]*PRIVATE KEY|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})"
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _unique_capped(items: Sequence[str], cap: int = 8) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        cleaned = item.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
        if len(out) >= cap:
            break
    return out


def write_spool(
    raw_text: str,
    *,
    spool_dir: str | Path = DEFAULT_SPOOL_DIR,
) -> tuple[Path, str]:
    """Write full raw output to a content-addressed ``<sha256>.txt`` spool file."""
    data = raw_text.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    target_dir = Path(spool_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    spool_path = target_dir / f"{digest}.txt"
    if not spool_path.exists():
        spool_path.write_bytes(data)
    return spool_path, digest


def extract_deterministic_receipts(raw_text: str) -> dict[str, Any]:
    """Extract deterministic receipts without any LLM call."""
    exit_code: int | None = None
    m_exit = _EXIT_CODE_RE.search(raw_text)
    if m_exit:
        try:
            exit_code = int(m_exit.group(1))
        except ValueError:
            exit_code = None

    file_paths = _unique_capped(_FILE_PATH_RE.findall(raw_text), cap=8)
    # Keep likely git SHAs (avoid pure decimal strings like line numbers or timestamps).
    raw_shas = [s for s in _SHA_RE.findall(raw_text) if not s.isdigit()]
    shas = _unique_capped(raw_shas, cap=6)
    pr_urls = _unique_capped(_PR_URL_RE.findall(raw_text), cap=4)

    failing_lines: list[str] = []
    for line in raw_text.splitlines():
        if _FAILING_LINE_RE.search(line):
            failing_lines.append(line.strip()[:160])
            if len(failing_lines) >= 5:
                break

    has_secret_risk = bool(_SECRET_HINT_RE.search(raw_text))
    return {
        "exit_code": exit_code,
        "file_paths": file_paths,
        "shas": shas,
        "pr_urls": pr_urls,
        "failing_assertions": failing_lines,
        "has_secret_risk": has_secret_risk,
    }


def _resolve_live_filter_settings(*, transport: Any | None = None) -> dict[str, Any]:
    """Resolve effective config-controlled live Jev filter settings.

    Fail-closed: ``live`` is True only when config explicitly enables
    ``jev.live_hooks.tool_output_filter``, Jev is configured (or a transport
    is injected), and the W105-J ``compute_judgment_cache_key`` gate passes.
    """
    jev_cfg: dict[str, Any] = {}
    if config_loader is not None:
        try:
            resolve_fn = getattr(config_loader, "resolve_jev_config", None)
            if callable(resolve_fn):
                loaded = resolve_fn()
                if isinstance(loaded, Mapping):
                    jev_cfg = dict(loaded)
            else:
                load_fn = getattr(config_loader, "load_config", None)
                if callable(load_fn):
                    loaded = load_fn()
                    if isinstance(loaded, Mapping) and isinstance(loaded.get("jev"), Mapping):
                        jev_cfg = dict(loaded["jev"])
        except Exception:
            jev_cfg = {}

    enabled = bool(jev_cfg.get("enabled", True))
    live_hooks = jev_cfg.get("live_hooks") if isinstance(jev_cfg.get("live_hooks"), Mapping) else {}
    hook_enabled = bool(live_hooks.get("tool_output_filter", False))

    configured = (
        transport is not None
        or (
            jev_adapter is not None
            and callable(getattr(jev_adapter, "is_configured", None))
            and bool(jev_adapter.is_configured())
        )
    )
    w105j_ok = (
        transport is not None
        or (jev_adapter is not None and hasattr(jev_adapter, "compute_judgment_cache_key"))
    )

    if not enabled:
        live, reason = False, "jev_disabled"
    elif not hook_enabled:
        live, reason = False, "hook_disabled"
    elif not configured:
        live, reason = False, "jev_not_configured"
    elif not w105j_ok:
        live, reason = False, "w105j_gate_missing"
    else:
        live, reason = True, "live_enabled"

    budget_cfg = jev_cfg.get("budget") if isinstance(jev_cfg.get("budget"), Mapping) else {}
    max_tiles = min(16, max(1, int(budget_cfg.get("max_tiles_per_call", 16))))
    max_input_bytes = min(131072, max(1, int(budget_cfg.get("max_input_bytes", 131072))))
    timeout_s = min(4.0, max(0.1, float(budget_cfg.get("timeout_s", 4.0))))
    model = str(jev_cfg.get("model") or budget_cfg.get("model") or "jev-1.16.0")

    budget: Any | None = None
    budget_cls = getattr(jev_tile_search, "SearchBudget", None)
    if budget_cls is not None:
        try:
            sig = inspect.signature(budget_cls)
            params = sig.parameters
            kwargs: dict[str, Any] = {}
            if "max_tiles_per_call" in params:
                kwargs["max_tiles_per_call"] = max_tiles
            elif "max_requests" in params:
                kwargs["max_requests"] = max_tiles
            if "max_input_bytes" in params:
                kwargs["max_input_bytes"] = max_input_bytes
            elif "max_tokens" in params:
                kwargs["max_tokens"] = min(64000, max_input_bytes)
            if "timeout_s" in params:
                kwargs["timeout_s"] = timeout_s
            elif "max_seconds" in params:
                kwargs["max_seconds"] = timeout_s
            if "max_retries" in params and "max_retries" in budget_cfg:
                kwargs["max_retries"] = int(budget_cfg["max_retries"])
            if "verify_order" in params and "verify_order" in budget_cfg:
                kwargs["verify_order"] = bool(budget_cfg["verify_order"])
            budget = budget_cls(**kwargs)
            if not hasattr(budget, "max_tiles_per_call"):
                setattr(budget, "max_tiles_per_call", max_tiles)
            if not hasattr(budget, "max_input_bytes"):
                setattr(budget, "max_input_bytes", max_input_bytes)
            if not hasattr(budget, "timeout_s"):
                setattr(budget, "timeout_s", timeout_s)
        except Exception:
            budget = None

    return {
        "live": live,
        "budget": budget,
        "model": model,
        "caller_scope": "hook:tool_output_filter",
        "reason": reason,
    }


def classify_keep_filter(
    raw_text: str,
    *,
    spool_path: str,
    receipts: Mapping[str, Any],
    opener: Callable[..., Any] | None = None,
    live: bool | None = None,
    budget: Any | None = None,
    model: str | None = None,
    transport: Any | None = None,
    caller_scope: str | None = None,
) -> dict[str, Any]:
    """Stage-1 System-1 keep-filter reusing ``jev_tile_search.search_haystack``."""
    criteria_map = {
        "failure_root_cause": "Does this text contain a failure root cause or failing assertion?",
        "binding_decision_or_sha": "Does this text contain a binding decision, commit SHA, or PR URL?",
        "is_dead_end_noise": "Is this text primarily dead-end noise or repetitive logs?",
        "security_or_secret_risk": "Does this text reveal a security issue or leaked secret?",
    }
    query = " ".join(DEFAULT_KEEP_CRITERIA)
    search_kwargs: dict[str, Any] = {
        "path": spool_path,
        "criteria": criteria_map,
        "budget": budget,
        "opener": opener,
        "live": live,
        "top_k": 3,
    }
    try:
        search_params = inspect.signature(jev_tile_search.search_haystack).parameters
    except (TypeError, ValueError):
        search_params = {}
    if model is not None and "model" in search_params:
        search_kwargs["model"] = model
    if transport is not None and "transport" in search_params:
        search_kwargs["transport"] = transport
    if caller_scope is not None and "caller_scope" in search_params:
        search_kwargs["caller_scope"] = caller_scope
    search_res = jev_tile_search.search_haystack(raw_text, query, **search_kwargs)

    citations = [c.format() for c in search_res.citations]
    top_score = search_res.citations[0].score if search_res.citations else 0.0
    fallback_reason = getattr(search_res, "fallback_reason", None)
    status = getattr(search_res, "status", None)
    is_offline = (
        status == "fallback"
        or fallback_reason in (
            "offline_deterministic",
            "jev_unavailable",
            "missing_api_key",
            "timeout",
            "unavailable",
            "budget_exhausted",
        )
        or (status == "no_match" and fallback_reason not in (None, "abstained_low_relevance"))
    )
    source = "offline_deterministic" if is_offline else "jev"

    has_failure = bool(receipts.get("failing_assertions")) or (
        receipts.get("exit_code") not in (None, 0)
    )
    has_binding = bool(receipts.get("shas") or receipts.get("pr_urls"))
    has_secret = bool(receipts.get("has_secret_risk"))

    if has_secret:
        action = "keep_verbatim"
    elif source == "jev":
        if search_res.abstained or top_score < 0.25:
            action = "evict_to_graveyard"
        elif has_failure or top_score >= 0.85:
            action = "keep_verbatim"
        else:
            action = "compress_to_receipt"
    else:
        if has_failure or has_binding:
            action = "compress_to_receipt"
        else:
            action = "evict_to_graveyard"

    return {
        "action": action,
        "scores": {"top_citation_score": round(float(top_score), 4)},
        "citations": citations,
        "source": source,
        "fallback_reason": search_res.fallback_reason,
    }


def _build_receipt_card(
    *,
    action: str,
    spool_path: str,
    original_bytes: int,
    receipts: Mapping[str, Any],
    citations: Sequence[str],
    summary: str | None = None,
) -> str:
    """Build a compact ~600B receipt card guaranteed <= TARGET_CARD_MAX_BYTES."""
    parts = [
        f"[SPOOL RECEIPT] action={action} orig={original_bytes}B",
        f"spool={spool_path}",
    ]
    if receipts.get("exit_code") is not None:
        parts.append(f"exit={receipts['exit_code']}")
    if receipts.get("shas"):
        parts.append(f"shas={','.join(receipts['shas'][:3])}")
    if receipts.get("pr_urls"):
        parts.append(f"pr={receipts['pr_urls'][0]}")
    if receipts.get("failing_assertions"):
        parts.append(f"fail={receipts['failing_assertions'][0][:120]}")
    if citations:
        parts.append(f"cites={','.join(citations[:3])}")
    if summary:
        parts.append(f"summary={summary.strip()[:160]}")

    card = " | ".join(parts)
    encoded = card.encode("utf-8")
    if len(encoded) > TARGET_CARD_MAX_BYTES:
        card = encoded[: TARGET_CARD_MAX_BYTES - 3].decode("utf-8", errors="ignore") + "..."
    return card


def _append_jsonl(path: str | Path, record: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(record), ensure_ascii=False) + "\n")


def record_spool_reread_label(
    spool_sha256: str,
    *,
    was_reread: bool,
    predicted_action: str = "compress_to_receipt",
    predicted_prob: float | None = None,
    ledger_path: str | Path = DEFAULT_LEDGER_PATH,
) -> dict[str, Any]:
    """Record free ground-truth Brier calibration label from spool-reread signal.

    If the agent never re-reads the raw spool file, implicit ``correct = 1``.
    If the agent had to re-read the spool file, implicit ``correct = 0``.
    """
    correct = 0 if was_reread else 1
    entry: dict[str, Any] = {
        "ts": _utc_now(),
        "event": "spool_reread_calibration",
        "spool_sha256": spool_sha256,
        "predicted_action": predicted_action,
        "was_reread": bool(was_reread),
        "correct": correct,
    }
    if predicted_prob is not None:
        p = max(0.0, min(1.0, float(predicted_prob)))
        entry["predicted_prob"] = round(p, 4)
        entry["brier_error"] = round((p - float(correct)) ** 2, 6)
    _append_jsonl(ledger_path, entry)
    return entry


def filter_tool_output(
    raw_text: str,
    *,
    threshold_bytes: int = DEFAULT_THRESHOLD_BYTES,
    spool_dir: str | Path = DEFAULT_SPOOL_DIR,
    ledger_path: str | Path = DEFAULT_LEDGER_PATH,
    opener: Callable[..., Any] | None = None,
    live: bool | None = None,
    budget: Any | None = None,
    model: str | None = None,
    transport: Any | None = None,
    caller_scope: str | None = None,
    llm_summarizer: Callable[[str, Mapping[str, Any]], str] | None = None,
    log_ledger: bool = True,
) -> dict[str, Any]:
    """Filter oversized tool output into a lossless spool + compact receipt card."""
    original_bytes = len(raw_text.encode("utf-8"))
    if original_bytes <= threshold_bytes:
        return {
            "spooled": False,
            "text": raw_text,
            "bytes": original_bytes,
        }

    spool_path, digest = write_spool(raw_text, spool_dir=spool_dir)
    receipts = extract_deterministic_receipts(raw_text)
    keep = classify_keep_filter(
        raw_text,
        spool_path=str(spool_path),
        receipts=receipts,
        opener=opener,
        live=live,
        budget=budget,
        model=model,
        transport=transport,
        caller_scope=caller_scope,
    )
    action = keep["action"]

    # Stage 2: Fast LLM summarizer runs ONLY on spans flagged compress_to_receipt.
    llm_used = False
    summary: str | None = None
    if action == "compress_to_receipt" and llm_summarizer is not None:
        summary = llm_summarizer(raw_text, receipts)
        llm_used = True

    card = _build_receipt_card(
        action=action,
        spool_path=str(spool_path),
        original_bytes=original_bytes,
        receipts=receipts,
        citations=keep["citations"],
        summary=summary,
    )
    card_bytes = len(card.encode("utf-8"))

    if log_ledger:
        _append_jsonl(
            ledger_path,
            {
                "ts": _utc_now(),
                "event": "spool_filter_prediction",
                "spool_sha256": digest,
                "action": action,
                "source": keep["source"],
                "original_bytes": original_bytes,
                "card_bytes": card_bytes,
                "llm_used": llm_used,
            },
        )

    return {
        "spooled": True,
        "spool_path": str(spool_path),
        "sha256": digest,
        "action": action,
        "receipts": receipts,
        "card": card,
        "card_bytes": card_bytes,
        "original_bytes": original_bytes,
        "source": keep["source"],
        "citations": keep["citations"],
        "llm_used": llm_used,
    }


def handle_post_tool_use(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """PostToolUse hook entrypoint called by ``hooks/post_tool_use.py``.

    Extracts text from common tool-response payload keys, skips payloads below
    ``DEFAULT_THRESHOLD_BYTES``, and runs ``filter_tool_output`` in offline mode
    when oversized. Never raises (fail-open).
    """
    if not isinstance(payload, Mapping):
        return None
    raw_output: Any = None
    for key in ("tool_output", "tool_response", "output", "result", "response"):
        val = payload.get(key)
        if val is not None:
            raw_output = val
            break
    if raw_output is None:
        return None
    if isinstance(raw_output, str):
        raw_text = raw_output
    else:
        try:
            raw_text = json.dumps(raw_output, ensure_ascii=False)
        except (TypeError, ValueError):
            raw_text = str(raw_output)
    if len(raw_text.encode("utf-8")) <= DEFAULT_THRESHOLD_BYTES:
        return None
    try:
        settings = _resolve_live_filter_settings()
        return filter_tool_output(
            raw_text,
            live=settings["live"],
            budget=settings["budget"],
            model=settings["model"],
            caller_scope=settings["caller_scope"],
        )
    except Exception:
        return None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tool_output_spooled_filter",
        description="Spool oversized tool output and emit a compact receipt card.",
    )
    parser.add_argument("--file", "-f", help="Optional input file (defaults to stdin)")
    parser.add_argument("--threshold-bytes", type=int, default=DEFAULT_THRESHOLD_BYTES)
    parser.add_argument("--spool-dir", default=str(DEFAULT_SPOOL_DIR))
    parser.add_argument("--ledger-path", default=str(DEFAULT_LEDGER_PATH))
    parser.add_argument("--offline", action="store_true", help="Force deterministic offline mode")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.file:
        raw_text = Path(args.file).read_text(encoding="utf-8", errors="replace")
    else:
        raw_text = sys.stdin.read()

    result = filter_tool_output(
        raw_text,
        threshold_bytes=args.threshold_bytes,
        spool_dir=args.spool_dir,
        ledger_path=args.ledger_path,
        live=False if args.offline else None,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
