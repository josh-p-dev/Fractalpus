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


def classify_keep_filter(
    raw_text: str,
    *,
    spool_path: str,
    receipts: Mapping[str, Any],
    opener: Callable[..., Any] | None = None,
    live: bool | None = None,
    budget: Any | None = None,
) -> dict[str, Any]:
    """Stage-1 System-1 keep-filter reusing ``jev_tile_search.search_haystack``."""
    criteria_map = {
        "failure_root_cause": "Does this text contain a failure root cause or failing assertion?",
        "binding_decision_or_sha": "Does this text contain a binding decision, commit SHA, or PR URL?",
        "is_dead_end_noise": "Is this text primarily dead-end noise or repetitive logs?",
        "security_or_secret_risk": "Does this text reveal a security issue or leaked secret?",
    }
    query = " ".join(DEFAULT_KEEP_CRITERIA)
    search_res = jev_tile_search.search_haystack(
        raw_text,
        query,
        path=spool_path,
        criteria=criteria_map,
        budget=budget,
        opener=opener,
        live=live,
        top_k=3,
    )

    citations = [c.format() for c in search_res.citations]
    top_score = search_res.citations[0].score if search_res.citations else 0.0
    is_offline = search_res.fallback_reason in ("offline_deterministic", "jev_unavailable", "missing_api_key")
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
    return filter_tool_output(raw_text, live=False)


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
