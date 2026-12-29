"""Sanitized, shareable Swarm Replay Cards engine (stdlib-only).

Generates self-contained dark-mode SVG, HTML, and Markdown replay cards from
local swarm run metrics and PR receipts, with aggressive redaction and
fail-closed post-render privacy verification.
"""

from __future__ import annotations

import getpass
import html
import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REDACTED_PATH = "[REDACTED_PATH]"
REDACTED_USER = "[REDACTED_USER]"
REDACTED_EMAIL = "[REDACTED_EMAIL]"
REDACTED_SECRET = "[REDACTED_SECRET]"
REDACTED_PROMPT = "[REDACTED_PROMPT]"

SUPPORTED_FORMATS = ("svg", "html", "md")

_SENSITIVE_PROMPT_KEYS = frozenset(
    {
        "prompt",
        "raw_prompt",
        "user_prompt",
        "system_prompt",
        "brief",
        "messages",
        "prompt_text",
        "instructions",
    }
)

_FILE_URI_RE = re.compile(r"file://[^\s\"'<>)\]]+", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>)\]]*")
_POSIX_SENSITIVE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:Users|home|root|tmp)/[^\s\"'<>)\]]*"
)

_PATH_USER_EXTRACT_RES = (
    re.compile(r"(?:^|[\\/])Users[\\/]([^\\/\s\"'<>)\]]+)", re.IGNORECASE),
    re.compile(r"(?:^|/)home/([^/\s\"'<>)\]]+)", re.IGNORECASE),
)

_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"
)

_TOKEN_PREFIX_RE = re.compile(
    r"\b(?:ghp_[A-Za-z0-9_]+|gho_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|"
    r"sk-or-[A-Za-z0-9_\-]+|sk-[A-Za-z0-9_\-]{6,}|"
    r"AIza[0-9A-Za-z_\-]{10,}|AKIA[0-9A-Z]{12,}|xoxb-[A-Za-z0-9_\-]+)"
)

_TOKEN_PREFIX_LEAK_RE = re.compile(
    r"\b(?:ghp_|gho_|github_pat_|sk-or-|sk-|AIza|AKIA|xoxb-)[A-Za-z0-9_\-]*"
)

_BEARER_RE = re.compile(
    r"(?i)\b(Bearer\s+)(?!\[REDACTED_SECRET\])([^\s\"'<>),;]+)"
)

_KV_SECRET_RE = re.compile(
    r"(?i)\b(token|api_key|password|secret)(\s*[:=]\s*)(?!\[REDACTED_SECRET\])([^\s\"'<>),;]+)"
)

_PROMPT_BLOCK_RE = re.compile(
    r"<(USER_REQUEST|SYSTEM_MESSAGE)>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)

_PROMPT_TAG_RE = re.compile(
    r"<(?:USER_REQUEST|SYSTEM_MESSAGE)>",
    re.IGNORECASE,
)

_PROMPT_KV_RE = re.compile(
    r"(?i)\b(system_prompt|raw_prompt|user_prompt|prompt_text)(\s*[:=]\s*)(?!\[REDACTED_PROMPT\])([^\n\r]+)"
)

_PROMPT_KV_LEAK_RE = re.compile(
    r"(?i)\b(?:system_prompt|raw_prompt|user_prompt|prompt_text)\s*[:=]\s*(?!\[REDACTED_PROMPT\])"
)


class PrivacyLeakError(RuntimeError):
    """Raised when fail-closed verification detects a privacy leak."""


@dataclass
class ReplayCardSummary:
    """Normalized, sanitized metrics rendered into a Swarm Replay Card."""

    title: str = "Fractalpus Swarm Replay"
    wave_topology: dict[str, Any] = field(
        default_factory=lambda: {
            "levels": 0,
            "lanes": 0,
            "workers": 0,
            "topology_label": "0L / 0 lanes / 0 workers",
        }
    )
    prs_merged: int = 0
    prs: list[dict[str, Any]] = field(default_factory=list)
    ci_latency_seconds: float | None = None
    ci_latency_label: str = "n/a"
    test_delta: dict[str, int] = field(
        default_factory=lambda: {"passed": 0, "added": 0, "failed": 0}
    )
    cost_arbitrage: dict[str, Any] = field(
        default_factory=lambda: {
            "estimated_usd": 0.0,
            "baseline_usd": 0.0,
            "savings_pct": 0.0,
        }
    )
    generated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    sources_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "title": self.title,
            "wave_topology": dict(self.wave_topology),
            "prs_merged": self.prs_merged,
            "prs": [dict(item) for item in self.prs],
            "ci_latency_seconds": self.ci_latency_seconds,
            "ci_latency_label": self.ci_latency_label,
            "test_delta": dict(self.test_delta),
            "cost_arbitrage": dict(self.cost_arbitrage),
            "generated_at": self.generated_at,
            "sources_count": self.sources_count,
        }


def _collect_usernames(
    extra_usernames: Iterable[str] = (),
    text: str | None = None,
) -> list[str]:
    candidates: set[str] = set()
    for getter in (getpass.getuser, lambda: os.environ.get("USERNAME", ""), lambda: os.environ.get("USER", "")):
        try:
            value = getter()
        except (OSError, KeyError, ImportError):
            value = ""
        if value:
            candidates.add(value.strip())
    for name in extra_usernames:
        if name and isinstance(name, str):
            candidates.add(name.strip())
    if text:
        for pat in _PATH_USER_EXTRACT_RES:
            for match in pat.findall(text):
                if match and match != REDACTED_USER:
                    candidates.add(match.strip())
    return sorted(
        (u for u in candidates if len(u) >= 3 and u.lower() not in {"redacted_user", "public", "default", "shared"}),
        key=len,
        reverse=True,
    )


def _redact_usernames(text: str, usernames: list[str]) -> str:
    result = text
    for username in usernames:
        pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(username)}(?![A-Za-z0-9_])", re.IGNORECASE)
        result = pattern.sub(REDACTED_USER, result)
    return result


def sanitize_text(text: str, extra_usernames: Iterable[str] = ()) -> str:
    """Redact local paths, usernames, emails, secrets, and prompt markers from text."""
    if not text:
        return ""
    usernames = _collect_usernames(extra_usernames, text=text)
    result = _PROMPT_BLOCK_RE.sub(REDACTED_PROMPT, text)
    result = _PROMPT_TAG_RE.sub(REDACTED_PROMPT, result)
    result = _PROMPT_KV_RE.sub(rf"\1\2{REDACTED_PROMPT}", result)
    result = _FILE_URI_RE.sub(REDACTED_PATH, result)
    result = _WIN_PATH_RE.sub(REDACTED_PATH, result)
    result = _POSIX_SENSITIVE_PATH_RE.sub(REDACTED_PATH, result)
    result = _EMAIL_RE.sub(REDACTED_EMAIL, result)
    result = _BEARER_RE.sub(rf"\1{REDACTED_SECRET}", result)
    result = _KV_SECRET_RE.sub(rf"\1\2{REDACTED_SECRET}", result)
    result = _TOKEN_PREFIX_RE.sub(REDACTED_SECRET, result)
    result = _redact_usernames(result, usernames)
    return result


def _extract_usernames_from_data(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, str):
        for pat in _PATH_USER_EXTRACT_RES:
            for match in pat.findall(value):
                if match and match != REDACTED_USER:
                    found.add(match.strip())
    elif isinstance(value, dict):
        for key, item in value.items():
            found.update(_extract_usernames_from_data(str(key)))
            found.update(_extract_usernames_from_data(item))
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            found.update(_extract_usernames_from_data(item))
    return found


def _sanitize_data_inner(value: Any, usernames: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return sanitize_text(value, extra_usernames=usernames)
    if isinstance(value, dict):
        cleaned: dict[Any, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if key_str.lower() in _SENSITIVE_PROMPT_KEYS:
                cleaned[key_str] = REDACTED_PROMPT
            else:
                cleaned[sanitize_text(key_str, extra_usernames=usernames)] = _sanitize_data_inner(
                    item, usernames
                )
        return cleaned
    if isinstance(value, list):
        return [_sanitize_data_inner(item, usernames) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_data_inner(item, usernames) for item in value]
    if isinstance(value, set):
        return [_sanitize_data_inner(item, usernames) for item in value]
    if isinstance(value, Path):
        return REDACTED_PATH
    return value


def sanitize_data(value: Any, extra_usernames: Iterable[str] = ()) -> Any:
    """Recursively sanitize dicts, lists, tuples, sets, and strings."""
    collected = _extract_usernames_from_data(value)
    for name in extra_usernames:
        if name and isinstance(name, str):
            collected.add(name.strip())
    return _sanitize_data_inner(value, tuple(collected))


def assert_no_privacy_leaks(rendered: str, extra_usernames: Iterable[str] = ()) -> None:
    """Fail-closed scanner that raises PrivacyLeakError on any surviving leak pattern.

    Error messages report only matched category names and never echo raw values.
    """
    categories: list[str] = []

    if _FILE_URI_RE.search(rendered):
        categories.append("file_uri")
    if _WIN_PATH_RE.search(rendered):
        categories.append("windows_path")
    if _POSIX_SENSITIVE_PATH_RE.search(rendered):
        categories.append("posix_sensitive_path")
    if _EMAIL_RE.search(rendered):
        categories.append("email_address")
    if _TOKEN_PREFIX_LEAK_RE.search(rendered):
        categories.append("token_prefix")
    if _BEARER_RE.search(rendered):
        categories.append("bearer_token")
    if _KV_SECRET_RE.search(rendered):
        categories.append("kv_secret")
    if _PROMPT_TAG_RE.search(rendered) or _PROMPT_KV_LEAK_RE.search(rendered):
        categories.append("prompt_marker")

    usernames = _collect_usernames(extra_usernames)
    # Strip already-redacted placeholder before username scan to avoid false positives.
    scrubbed = rendered.replace(REDACTED_USER, "")
    for username in usernames:
        pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(username)}(?![A-Za-z0-9_])", re.IGNORECASE)
        if pattern.search(scrubbed):
            categories.append("os_username")
            break

    if categories:
        unique = ", ".join(dict.fromkeys(categories))
        raise PrivacyLeakError(f"Privacy leak detected in rendered output: {unique}")


def _format_latency(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    if seconds < 0:
        return "n/a"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes = int(seconds // 60)
    rem = seconds - (minutes * 60)
    return f"{minutes}m {rem:.0f}s"


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _discover_json_files(input_path: Path | None, repo_root: Path | None) -> list[Path]:
    if input_path is not None:
        if input_path.is_file():
            return [input_path]
        if input_path.is_dir():
            return sorted(p for p in input_path.rglob("*.json") if p.is_file())
        return []

    root = repo_root if repo_root is not None else Path.cwd()
    discovered: list[Path] = []
    shifts_dir = root / ".ops" / "shifts"
    if shifts_dir.is_dir():
        discovered.extend(sorted(p for p in shifts_dir.rglob("*.json") if p.is_file()))
    done_file = root / "DONE.json"
    if done_file.is_file():
        discovered.append(done_file)
    ops_done = root / ".ops" / "DONE.json"
    if ops_done.is_file():
        discovered.append(ops_done)
    return discovered


def _load_json_payloads_with_usernames(
    files: list[Path],
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    raw_items: list[Any] = []
    discovered_usernames: set[str] = set()
    for path in files:
        try:
            raw = path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        raw_items.append(parsed)
        discovered_usernames.update(_extract_usernames_from_data(parsed))

    extra = tuple(discovered_usernames)
    payloads: list[dict[str, Any]] = []
    for parsed in raw_items:
        sanitized = sanitize_data(parsed, extra_usernames=extra)
        if isinstance(sanitized, dict):
            payloads.append(sanitized)
        elif isinstance(sanitized, list):
            for item in sanitized:
                if isinstance(item, dict):
                    payloads.append(item)
    return payloads, extra


def _load_json_payloads(files: list[Path]) -> list[dict[str, Any]]:
    payloads, _ = _load_json_payloads_with_usernames(files)
    return payloads


def _load_replay_metrics_with_usernames(
    input_path: Path | None = None,
    repo_root: Path | None = None,
) -> tuple[ReplayCardSummary, tuple[str, ...]]:
    files = _discover_json_files(input_path=input_path, repo_root=repo_root)
    payloads, extra_usernames = _load_json_payloads_with_usernames(files)

    if not payloads:
        return ReplayCardSummary(sources_count=0), extra_usernames

    title = "Fractalpus Swarm Replay"
    levels = 0
    lanes = 0
    workers = 0
    prs_merged = 0
    prs: list[dict[str, Any]] = []
    latencies: list[float] = []
    passed = 0
    added = 0
    failed = 0
    estimated_usd = 0.0
    baseline_usd = 0.0
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for data in payloads:
        if isinstance(data.get("title"), str) and data["title"].strip():
            title = sanitize_text(data["title"].strip(), extra_usernames=extra_usernames)
        if isinstance(data.get("generated_at"), str) and data["generated_at"].strip():
            generated_at = sanitize_text(data["generated_at"].strip(), extra_usernames=extra_usernames)

        topo = data.get("wave_topology")
        if isinstance(topo, dict):
            levels = max(levels, _safe_int(topo.get("levels"), 0))
            lanes = max(lanes, _safe_int(topo.get("lanes"), 0))
            workers = max(workers, _safe_int(topo.get("workers"), 0))
        else:
            levels = max(levels, _safe_int(data.get("levels"), 0))
            lanes = max(lanes, _safe_int(data.get("lanes"), 0))
            workers = max(workers, _safe_int(data.get("workers"), 0))

        raw_prs = data.get("prs")
        if isinstance(raw_prs, list):
            for entry in raw_prs:
                if isinstance(entry, dict):
                    pr_num = _safe_int(entry.get("number"), 0)
                    pr_title = sanitize_text(
                        str(entry.get("title", "")).strip(),
                        extra_usernames=extra_usernames,
                    )
                    if pr_num or pr_title:
                        prs.append({"number": pr_num, "title": pr_title[:80]})
        if "prs_merged" in data:
            prs_merged = max(prs_merged, _safe_int(data.get("prs_merged"), 0))

        lat = data.get("ci_latency_seconds")
        if lat is not None:
            val = _safe_float(lat, -1.0)
            if val >= 0:
                latencies.append(val)

        delta = data.get("test_delta")
        if isinstance(delta, dict):
            passed = max(passed, _safe_int(delta.get("passed"), 0))
            added = max(added, _safe_int(delta.get("added"), 0))
            failed = max(failed, _safe_int(delta.get("failed"), 0))

        cost = data.get("cost_arbitrage")
        if isinstance(cost, dict):
            estimated_usd = max(estimated_usd, _safe_float(cost.get("estimated_usd"), 0.0))
            baseline_usd = max(baseline_usd, _safe_float(cost.get("baseline_usd"), 0.0))

    if prs_merged == 0 and prs:
        prs_merged = len(prs)

    ci_latency: float | None = (
        round(sum(latencies) / len(latencies), 2) if latencies else None
    )
    savings_pct = (
        round(((baseline_usd - estimated_usd) / baseline_usd) * 100.0, 1)
        if baseline_usd > 0
        else 0.0
    )

    topology_label = f"{levels}L / {lanes} lanes / {workers} workers"
    return (
        ReplayCardSummary(
            title=sanitize_text(title, extra_usernames=extra_usernames),
            wave_topology={
                "levels": levels,
                "lanes": lanes,
                "workers": workers,
                "topology_label": topology_label,
            },
            prs_merged=prs_merged,
            prs=prs[:12],
            ci_latency_seconds=ci_latency,
            ci_latency_label=_format_latency(ci_latency),
            test_delta={"passed": passed, "added": added, "failed": failed},
            cost_arbitrage={
                "estimated_usd": round(estimated_usd, 4),
                "baseline_usd": round(baseline_usd, 4),
                "savings_pct": savings_pct,
            },
            generated_at=generated_at,
            sources_count=len(payloads),
        ),
        extra_usernames,
    )


def load_replay_metrics(
    input_path: Path | None = None,
    repo_root: Path | None = None,
) -> ReplayCardSummary:
    """Load and normalize sanitized replay card metrics from JSON receipts."""
    summary, _ = _load_replay_metrics_with_usernames(
        input_path=input_path,
        repo_root=repo_root,
    )
    return summary


def _render_svg(summary: ReplayCardSummary) -> str:
    title = html.escape(sanitize_text(summary.title))
    topo_label = html.escape(sanitize_text(str(summary.wave_topology.get("topology_label", "n/a"))))
    prs_val = html.escape(str(summary.prs_merged))
    ci_val = html.escape(sanitize_text(summary.ci_latency_label))
    passed = _safe_int(summary.test_delta.get("passed"), 0)
    added = _safe_int(summary.test_delta.get("added"), 0)
    failed = _safe_int(summary.test_delta.get("failed"), 0)
    test_val = html.escape(f"{passed} pass / +{added} new / {failed} fail")
    savings = _safe_float(summary.cost_arbitrage.get("savings_pct"), 0.0)
    est_usd = _safe_float(summary.cost_arbitrage.get("estimated_usd"), 0.0)
    cost_val = html.escape(f"{savings:.1f}% saved (${est_usd:.2f})")
    gen_at = html.escape(sanitize_text(summary.generated_at))
    sources = html.escape(str(summary.sources_count))

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="840" height="360" viewBox="0 0 840 360" role="img" aria-label="{title}">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#0b1020"/>
      <stop offset="100%" stop-color="#131c31"/>
    </linearGradient>
    <linearGradient id="accent" x1="0" y1="0" x2="1" y2="0">
      <stop offset="0%" stop-color="#38bdf8"/>
      <stop offset="100%" stop-color="#818cf8"/>
    </linearGradient>
  </defs>
  <rect x="0" y="0" width="840" height="360" rx="16" fill="url(#bg)" stroke="#24324d" stroke-width="2"/>
  <rect x="0" y="0" width="840" height="6" rx="3" fill="url(#accent)"/>
  <text x="36" y="54" fill="#e2e8f0" font-family="system-ui,-apple-system,Segoe UI,sans-serif" font-size="24" font-weight="700">{title}</text>
  <text x="36" y="80" fill="#94a3b8" font-family="system-ui,-apple-system,Segoe UI,sans-serif" font-size="13">Sanitized Swarm Replay Card  |  Sources: {sources}  |  Generated: {gen_at}</text>

  <g transform="translate(36,110)">
    <rect width="372" height="92" rx="10" fill="#16213a" stroke="#2a3a5c"/>
    <text x="20" y="30" fill="#7dd3fc" font-family="system-ui,-apple-system,Segoe UI,sans-serif" font-size="12" font-weight="600">WAVE TOPOLOGY</text>
    <text x="20" y="64" fill="#f8fafc" font-family="ui-monospace,SFMono-Regular,Consolas,monospace" font-size="20" font-weight="700">{topo_label}</text>
  </g>

  <g transform="translate(432,110)">
    <rect width="372" height="92" rx="10" fill="#16213a" stroke="#2a3a5c"/>
    <text x="20" y="30" fill="#a5b4fc" font-family="system-ui,-apple-system,Segoe UI,sans-serif" font-size="12" font-weight="600">PRS MERGED</text>
    <text x="20" y="64" fill="#f8fafc" font-family="ui-monospace,SFMono-Regular,Consolas,monospace" font-size="28" font-weight="700">{prs_val}</text>
  </g>

  <g transform="translate(36,220)">
    <rect width="240" height="92" rx="10" fill="#16213a" stroke="#2a3a5c"/>
    <text x="20" y="30" fill="#34d399" font-family="system-ui,-apple-system,Segoe UI,sans-serif" font-size="12" font-weight="600">CI LATENCY</text>
    <text x="20" y="64" fill="#f8fafc" font-family="ui-monospace,SFMono-Regular,Consolas,monospace" font-size="22" font-weight="700">{ci_val}</text>
  </g>

  <g transform="translate(298,220)">
    <rect width="256" height="92" rx="10" fill="#16213a" stroke="#2a3a5c"/>
    <text x="20" y="30" fill="#fbbf24" font-family="system-ui,-apple-system,Segoe UI,sans-serif" font-size="12" font-weight="600">TEST DELTA</text>
    <text x="20" y="64" fill="#f8fafc" font-family="ui-monospace,SFMono-Regular,Consolas,monospace" font-size="16" font-weight="700">{test_val}</text>
  </g>

  <g transform="translate(576,220)">
    <rect width="228" height="92" rx="10" fill="#16213a" stroke="#2a3a5c"/>
    <text x="20" y="30" fill="#f472b6" font-family="system-ui,-apple-system,Segoe UI,sans-serif" font-size="12" font-weight="600">COST ARBITRAGE</text>
    <text x="20" y="64" fill="#f8fafc" font-family="ui-monospace,SFMono-Regular,Consolas,monospace" font-size="16" font-weight="700">{cost_val}</text>
  </g>

  <text x="36" y="340" fill="#64748b" font-family="system-ui,-apple-system,Segoe UI,sans-serif" font-size="11">Privacy-verified: zero local paths, usernames, secrets, or raw prompts</text>
</svg>
"""


def _render_html(summary: ReplayCardSummary) -> str:
    title = html.escape(sanitize_text(summary.title))
    topo_label = html.escape(sanitize_text(str(summary.wave_topology.get("topology_label", "n/a"))))
    prs_val = html.escape(str(summary.prs_merged))
    ci_val = html.escape(sanitize_text(summary.ci_latency_label))
    passed = _safe_int(summary.test_delta.get("passed"), 0)
    added = _safe_int(summary.test_delta.get("added"), 0)
    failed = _safe_int(summary.test_delta.get("failed"), 0)
    savings = _safe_float(summary.cost_arbitrage.get("savings_pct"), 0.0)
    est_usd = _safe_float(summary.cost_arbitrage.get("estimated_usd"), 0.0)
    base_usd = _safe_float(summary.cost_arbitrage.get("baseline_usd"), 0.0)
    gen_at = html.escape(sanitize_text(summary.generated_at))

    pr_items = ""
    if summary.prs:
        rows = []
        for entry in summary.prs:
            num = html.escape(str(_safe_int(entry.get("number"), 0)))
            ptitle = html.escape(sanitize_text(str(entry.get("title", ""))))
            rows.append(f"<li><span class=\"pr-num\">#{num}</span> {ptitle}</li>")
        pr_items = "<ul class=\"pr-list\">" + "".join(rows) + "</ul>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{title}</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin: 0; padding: 24px; background: #0b1020; color: #e2e8f0; font-family: system-ui, -apple-system, Segoe UI, sans-serif; }}
  .card {{ max-width: 820px; margin: 0 auto; background: #131c31; border: 1px solid #24324d; border-radius: 16px; padding: 28px; box-shadow: 0 12px 32px rgba(0,0,0,0.4); }}
  h1 {{ margin: 0 0 6px; font-size: 24px; }}
  .meta {{ margin: 0 0 22px; color: #94a3b8; font-size: 13px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px; }}
  .tile {{ background: #16213a; border: 1px solid #2a3a5c; border-radius: 10px; padding: 16px; }}
  .label {{ font-size: 11px; letter-spacing: 0.08em; text-transform: uppercase; color: #7dd3fc; font-weight: 700; margin-bottom: 6px; }}
  .value {{ font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 20px; font-weight: 700; color: #f8fafc; }}
  .pr-list {{ list-style: none; padding: 0; margin: 18px 0 0; }}
  .pr-list li {{ padding: 6px 0; border-top: 1px solid #24324d; font-size: 14px; }}
  .pr-num {{ color: #a5b4fc; font-family: ui-monospace, SFMono-Regular, Consolas, monospace; margin-right: 6px; }}
  .footer {{ margin-top: 20px; font-size: 12px; color: #64748b; }}
</style>
</head>
<body>
  <main class="card">
    <h1>{title}</h1>
    <p class="meta">Sanitized Swarm Replay Card &middot; Sources: {summary.sources_count} &middot; Generated: {gen_at}</p>
    <section class="grid">
      <div class="tile"><div class="label">Wave Topology</div><div class="value">{topo_label}</div></div>
      <div class="tile"><div class="label">PRs Merged</div><div class="value">{prs_val}</div></div>
      <div class="tile"><div class="label">CI Latency</div><div class="value">{ci_val}</div></div>
      <div class="tile"><div class="label">Test Delta</div><div class="value">{passed} pass / +{added} / {failed} fail</div></div>
      <div class="tile"><div class="label">Cost Arbitrage</div><div class="value">{savings:.1f}% saved (${est_usd:.2f} / ${base_usd:.2f})</div></div>
    </section>
    {pr_items}
    <p class="footer">Privacy-verified: zero local paths, usernames, secrets, or raw prompts.</p>
  </main>
</body>
</html>
"""


def _render_md(summary: ReplayCardSummary) -> str:
    title = sanitize_text(summary.title)
    topo_label = sanitize_text(str(summary.wave_topology.get("topology_label", "n/a")))
    passed = _safe_int(summary.test_delta.get("passed"), 0)
    added = _safe_int(summary.test_delta.get("added"), 0)
    failed = _safe_int(summary.test_delta.get("failed"), 0)
    savings = _safe_float(summary.cost_arbitrage.get("savings_pct"), 0.0)
    est_usd = _safe_float(summary.cost_arbitrage.get("estimated_usd"), 0.0)
    base_usd = _safe_float(summary.cost_arbitrage.get("baseline_usd"), 0.0)

    lines = [
        f"# {title}",
        "",
        f"> Sanitized Swarm Replay Card | Sources: {summary.sources_count} | Generated: {sanitize_text(summary.generated_at)}",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Wave Topology | `{topo_label}` |",
        f"| PRs Merged | `{summary.prs_merged}` |",
        f"| CI Latency | `{sanitize_text(summary.ci_latency_label)}` |",
        f"| Test Delta | `{passed} pass / +{added} new / {failed} fail` |",
        f"| Cost Arbitrage | `{savings:.1f}% saved (${est_usd:.2f} vs ${base_usd:.2f})` |",
    ]
    if summary.prs:
        lines.extend(["", "## Merged PRs", ""])
        for entry in summary.prs:
            num = _safe_int(entry.get("number"), 0)
            ptitle = sanitize_text(str(entry.get("title", "")))
            lines.append(f"- **#{num}** {ptitle}")
    lines.extend(["", "*Privacy-verified: zero local paths, usernames, secrets, or raw prompts.*", ""])
    return "\n".join(lines)


def render_replay_card(
    summary: ReplayCardSummary,
    fmt: str = "svg",
    *,
    verify_privacy: bool = True,
    extra_usernames: Iterable[str] = (),
) -> str:
    """Render a ReplayCardSummary to svg, html, or md with optional fail-closed scan."""
    resolved = fmt.lower().strip()
    if resolved not in SUPPORTED_FORMATS:
        raise ValueError(f"Unsupported replay card format: {fmt!r}. Expected one of {SUPPORTED_FORMATS}.")

    if resolved == "svg":
        rendered = _render_svg(summary)
    elif resolved == "html":
        rendered = _render_html(summary)
    else:
        rendered = _render_md(summary)

    if verify_privacy:
        assert_no_privacy_leaks(rendered, extra_usernames=extra_usernames)
    return rendered


def _infer_format(out_path: Path, fmt: str | None) -> str:
    if fmt is not None:
        return fmt.lower().strip()
    suffix = out_path.suffix.lower()
    if suffix == ".svg":
        return "svg"
    if suffix in (".html", ".htm"):
        return "html"
    if suffix in (".md", ".markdown"):
        return "md"
    return "svg"


def generate_replay_card(
    out_path: Path,
    fmt: str | None = None,
    input_path: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Load metrics, render, fail-closed verify, and write replay card to out_path."""
    resolved_fmt = _infer_format(out_path, fmt)
    summary, extra_usernames = _load_replay_metrics_with_usernames(
        input_path=input_path,
        repo_root=repo_root,
    )
    rendered = render_replay_card(
        summary,
        fmt=resolved_fmt,
        verify_privacy=True,
        extra_usernames=extra_usernames,
    )
    encoded = rendered.encode("utf-8")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(encoded)

    return {
        "ok": True,
        "out_path": out_path.name,
        "format": resolved_fmt,
        "bytes": len(encoded),
        "summary": summary.to_dict(),
    }
