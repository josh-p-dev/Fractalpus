"""Rev 71 OURO02 Dad-Proof R7 HTML Founder Submission Queue.

Renders a self-contained, zero-external-CDN HTML5 dossier summarizing
Triple-Lock verdicts for Tier-B founder review and 1-click copy/submit.
All dynamic text is scrubbed of machine-local user paths and secret tokens
before HTML escaping. No automated external submission is ever performed.
"""

# wiring-exempt: reason=Staged Rev 71 OURO02 module wired by OURO01 metabolic CLI/init (#2897) expiry=2027-01-31

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import html
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Mapping, Sequence

try:
    from fractalpus.metabolic import ledger as _metabolic_ledger
except ImportError:
    _metabolic_ledger = None  # type: ignore[assignment]

DEFAULT_QUEUE_HTML_PATH = Path("D:/Fractalpus-ops/metabolic/submission_queue.html")
DECISION_EFFECT_PRODUCER = "metabolic.r7_submission_dossier"

_LOCAL_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z]:\\Users\\[^\s\"'<>|;,)]+"),
    re.compile(r"[A-Za-z]:/Users/[^\s\"'<>|;,)]+"),
    re.compile(r"(?<![A-Za-z0-9_:])/Users/[^\s\"'<>|;,)]+"),
    re.compile(r"(?<![A-Za-z0-9_:])/home/[^\s\"'<>|;,)]+"),
)

_BEARER_TOKEN_PATTERN = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}")

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{16,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|secret|token|password)\s*[:=]\s*[\"']?[A-Za-z0-9_\-+/=.]{12,}[\"']?"
    ),
)


@dataclass(frozen=True)
class SubmissionDossierEntry:
    """Single candidate entry rendered in the Dad-Proof R7 submission queue."""

    candidate_id: str
    title: str
    target_repo: str
    target_url: str
    bounty_usd: float
    verdict: Any
    patch_summary: str
    test_receipt_summary: str
    suggested_pr_body: str
    copy_command: str = ""


def sanitize_public_text(text: str) -> str:
    """Strip machine-local user paths and secret tokens before rendering."""
    if text is None:
        return ""
    cleaned = str(text)
    cleaned = _BEARER_TOKEN_PATTERN.sub(r"\1[REDACTED_SECRET]", cleaned)
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED_SECRET]", cleaned)
    for pattern in _LOCAL_PATH_PATTERNS:
        cleaned = pattern.sub("[REDACTED_LOCAL_PATH]", cleaned)
    return cleaned


def _esc(value: Any) -> str:
    """Sanitize and HTML-escape any dynamic value for safe rendering."""
    return html.escape(sanitize_public_text("" if value is None else str(value)), quote=True)


def _safe_url(raw_url: str) -> str:
    """Allow only http:// and https:// URLs after sanitization."""
    cleaned = sanitize_public_text(raw_url).strip()
    lower = cleaned.lower()
    if lower.startswith("https://") or lower.startswith("http://"):
        return html.escape(cleaned, quote=True)
    return "#"


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _extract_verdict_info(verdict: Any) -> dict[str, Any]:
    approved = bool(_get_field(verdict, "approved_for_founder_queue", False))
    lock1 = _get_field(verdict, "lock1")
    lock2 = _get_field(verdict, "lock2")
    lock3 = _get_field(verdict, "lock3")

    raw_reasons = _get_field(verdict, "rejection_reasons", ())
    if isinstance(raw_reasons, str):
        reasons = [raw_reasons] if raw_reasons.strip() else []
    elif isinstance(raw_reasons, Sequence):
        reasons = [str(r) for r in raw_reasons if str(r).strip()]
    else:
        reasons = []

    return {
        "approved": approved,
        "lock1_passed": bool(_get_field(lock1, "passed", False)),
        "lock2_passed": bool(_get_field(lock2, "passed", False)),
        "lock3_passed": bool(_get_field(lock3, "passed", False)),
        "rejection_reasons": reasons,
    }


def _build_decision_effect(
    *,
    consumer_id: str,
    entries_rendered: int,
    bytes_written: int,
    output_exists: bool,
    html_text: str,
) -> dict[str, Any]:
    normalized_consumer = str(consumer_id or "").strip()
    if not normalized_consumer:
        raise ValueError("consumer_id must be a non-empty string")
    if normalized_consumer == DECISION_EFFECT_PRODUCER:
        raise ValueError(
            f"consumer_id must differ from producer_id ({DECISION_EFFECT_PRODUCER})"
        )
    digest = hashlib.sha256(html_text.encode("utf-8")).hexdigest()[:16]
    changed = output_exists and bytes_written > 0
    state = "EFFECTIVE" if changed else "INVOKED"
    return {
        "schema": "DecisionEffectV1",
        "schema_version": "DecisionEffectV1",
        "producer_id": DECISION_EFFECT_PRODUCER,
        "consumer_id": normalized_consumer,
        "identified_consumer": normalized_consumer,
        "activation_mechanism": "metabolic.r7_submission_dossier.write_r7_submission_queue",
        "activation_mode": "default_on",
        "default_on": True,
        "provenance": "live_execution",
        "invoked": True,
        "state": state,
        "claimed_state": state,
        "crashes": 0,
        "crash_count": 0,
        "behavioral_delta": {
            "bytes_written": bytes_written,
            "entries_rendered": entries_rendered,
            "output_exists": output_exists,
            "changed": changed,
            "before": "raw_triple_lock_verdicts",
            "after": f"r7_queue_written:{entries_rendered}_entries",
            "receipt_id": f"r7-dossier:{digest}",
        },
    }


def _format_usd(amount: float) -> str:
    try:
        numeric = float(amount)
    except (TypeError, ValueError):
        numeric = 0.0
    return f"${numeric:,.2f}"


def _badge_html(label: str, passed: bool) -> str:
    state_cls = "badge-pass" if passed else "badge-fail"
    state_txt = "PASS" if passed else "FAIL"
    return f'<span class="badge {state_cls}">{_esc(label)}: {state_txt}</span>'


def render_r7_submission_queue_html(
    entries: Sequence[SubmissionDossierEntry],
    *,
    title: str = "Fractalpus Rev 71 — Tier-B 1-Click Founder Submission Queue",
) -> str:
    """Render a self-contained, zero-CDN Dad-Proof R7 HTML dashboard."""
    entry_list = list(entries)
    parsed = [(entry, _extract_verdict_info(entry.verdict)) for entry in entry_list]

    total_count = len(parsed)
    approved_count = sum(1 for _, info in parsed if info["approved"])
    rejected_count = total_count - approved_count
    approved_bounty_total = sum(
        float(entry.bounty_usd or 0.0) for entry, info in parsed if info["approved"]
    )

    cards_html: list[str] = []
    if not parsed:
        cards_html.append(
            '<section class="empty-state">'
            "<h2>Queue is Empty</h2>"
            "<p>No candidate dossiers are currently staged for founder review.</p>"
            "</section>"
        )
    else:
        for idx, (entry, info) in enumerate(parsed):
            approved = info["approved"]
            status_cls = "status-pass" if approved else "status-rejected"
            status_label = "PASS" if approved else "REJECTED"
            card_cls = "card card-approved" if approved else "card card-rejected"

            safe_href = _safe_url(entry.target_url)
            if safe_href == "#":
                url_html = f'<span class="target-link disabled">{_esc(entry.target_url or "N/A")}</span>'
            else:
                url_html = (
                    f'<a class="target-link" href="{safe_href}" '
                    'target="_blank" rel="noopener noreferrer">'
                    f"{_esc(entry.target_url)}</a>"
                )

            reasons_html = ""
            if info["rejection_reasons"]:
                items = "".join(
                    f"<li>{_esc(reason)}</li>" for reason in info["rejection_reasons"]
                )
                reasons_html = (
                    '<div class="rejection-box">'
                    "<strong>Rejection Reasons:</strong>"
                    f"<ul>{items}</ul>"
                    "</div>"
                )

            pr_id = f"pr-body-{idx}"
            patch_id = f"patch-summary-{idx}"
            cmd_id = f"copy-cmd-{idx}"

            copy_cmd_section = ""
            copy_cmd_btn = ""
            if str(entry.copy_command or "").strip():
                copy_cmd_btn = (
                    f'<button type="button" class="btn btn-secondary" '
                    f'data-copy-target="{cmd_id}">Copy Patch Command</button>'
                )
                copy_cmd_section = (
                    '<div class="field-block">'
                    '<div class="field-label">Patch Command</div>'
                    f'<pre id="{cmd_id}" class="code-box">{_esc(entry.copy_command)}</pre>'
                    "</div>"
                )

            card = (
                f'<article class="{card_cls}" data-candidate-id="{_esc(entry.candidate_id)}">'
                '<div class="card-header">'
                '<div class="card-title-group">'
                f'<span class="status-pill {status_cls}">{status_label}</span>'
                f'<h2>{_esc(entry.title)}</h2>'
                f'<div class="meta-line">'
                f'<span class="mono">{_esc(entry.candidate_id)}</span>'
                f' &middot; <span>{_esc(entry.target_repo)}</span>'
                f" &middot; {url_html}"
                "</div>"
                "</div>"
                f'<div class="bounty-pill">{_esc(_format_usd(entry.bounty_usd))}</div>'
                "</div>"
                '<div class="locks-row">'
                f'{_badge_html("Lock 1 (Evidence)", info["lock1_passed"])}'
                f'{_badge_html("Lock 2 (7-Noul Skeptic)", info["lock2_passed"])}'
                f'{_badge_html("Lock 3 (Tier-B Rail)", info["lock3_passed"])}'
                "</div>"
                f"{reasons_html}"
                '<div class="field-block">'
                '<div class="field-label">Patch Summary</div>'
                f'<pre id="{patch_id}" class="code-box">{_esc(entry.patch_summary)}</pre>'
                "</div>"
                '<div class="field-block">'
                '<div class="field-label">Test Receipt Summary</div>'
                f'<pre class="code-box">{_esc(entry.test_receipt_summary)}</pre>'
                "</div>"
                f"{copy_cmd_section}"
                '<div class="field-block">'
                '<div class="field-label">Suggested PR Body</div>'
                f'<textarea id="{pr_id}" class="pr-textarea" readonly>{_esc(entry.suggested_pr_body)}</textarea>'
                "</div>"
                '<div class="actions-row">'
                f'<button type="button" class="btn btn-primary" data-copy-target="{pr_id}">Copy PR Body</button>'
                f'<button type="button" class="btn btn-secondary" data-copy-target="{patch_id}">Copy Patch Summary</button>'
                f"{copy_cmd_btn}"
                '<span class="copy-feedback" aria-live="polite"></span>'
                "</div>"
                "</article>"
            )
            cards_html.append(card)

    escaped_title = _esc(title)
    body_cards = "\n".join(cards_html)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escaped_title}</title>
<style>
  :root {{
    --bg: #0b0f17;
    --surface: #131a26;
    --surface-alt: #0f1520;
    --border: #263246;
    --text: #e6edf7;
    --muted: #9aa7bd;
    --accent: #38bdf8;
    --pass-bg: #0d2f24;
    --pass-border: #1e7a58;
    --pass-text: #6ee7b7;
    --fail-bg: #35161b;
    --fail-border: #8f2d3d;
    --fail-text: #fda4af;
    --warn-bg: #33240a;
    --warn-border: #a16207;
    --warn-text: #fde68a;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    line-height: 1.5;
  }}
  .page {{
    max-width: 1120px;
    margin: 0 auto;
    padding: 24px 20px 48px;
  }}
  .tier-b-banner {{
    background: var(--warn-bg);
    border: 2px solid var(--warn-border);
    color: var(--warn-text);
    border-radius: 10px;
    padding: 14px 18px;
    font-weight: 700;
    letter-spacing: 0.02em;
    text-align: center;
    margin-bottom: 20px;
    font-size: 1rem;
  }}
  header h1 {{
    margin: 0 0 6px;
    font-size: 1.6rem;
    letter-spacing: -0.01em;
  }}
  header p {{
    margin: 0 0 20px;
    color: var(--muted);
    font-size: 0.95rem;
  }}
  .summary-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
    gap: 12px;
    margin-bottom: 24px;
  }}
  .summary-tile {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
  }}
  .summary-label {{
    color: var(--muted);
    font-size: 0.8rem;
    text-transform: uppercase;
    letter-spacing: 0.05em;
  }}
  .summary-value {{
    font-size: 1.45rem;
    font-weight: 700;
    margin-top: 4px;
  }}
  .summary-value.pass {{ color: var(--pass-text); }}
  .summary-value.fail {{ color: var(--fail-text); }}
  .card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 20px;
    margin-bottom: 18px;
  }}
  .card-approved {{ border-left: 5px solid var(--pass-border); }}
  .card-rejected {{ border-left: 5px solid var(--fail-border); }}
  .card-header {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 16px;
    flex-wrap: wrap;
    margin-bottom: 14px;
  }}
  .card-title-group h2 {{
    margin: 8px 0 4px;
    font-size: 1.2rem;
  }}
  .meta-line {{
    color: var(--muted);
    font-size: 0.88rem;
    word-break: break-word;
  }}
  .mono {{
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    color: var(--accent);
  }}
  .target-link {{
    color: var(--accent);
    text-decoration: none;
  }}
  .target-link:hover {{ text-decoration: underline; }}
  .target-link.disabled {{ color: var(--muted); }}
  .status-pill {{
    display: inline-block;
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 0.78rem;
    font-weight: 700;
    letter-spacing: 0.04em;
  }}
  .status-pass {{
    background: var(--pass-bg);
    border: 1px solid var(--pass-border);
    color: var(--pass-text);
  }}
  .status-rejected {{
    background: var(--fail-bg);
    border: 1px solid var(--fail-border);
    color: var(--fail-text);
  }}
  .bounty-pill {{
    background: var(--surface-alt);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 14px;
    font-size: 1.1rem;
    font-weight: 700;
    color: var(--pass-text);
    white-space: nowrap;
  }}
  .locks-row {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-bottom: 14px;
  }}
  .badge {{
    padding: 4px 10px;
    border-radius: 6px;
    font-size: 0.8rem;
    font-weight: 600;
  }}
  .badge-pass {{
    background: var(--pass-bg);
    border: 1px solid var(--pass-border);
    color: var(--pass-text);
  }}
  .badge-fail {{
    background: var(--fail-bg);
    border: 1px solid var(--fail-border);
    color: var(--fail-text);
  }}
  .rejection-box {{
    background: var(--fail-bg);
    border: 1px solid var(--fail-border);
    color: var(--fail-text);
    border-radius: 8px;
    padding: 10px 14px;
    margin-bottom: 14px;
    font-size: 0.9rem;
  }}
  .rejection-box ul {{
    margin: 6px 0 0;
    padding-left: 18px;
  }}
  .field-block {{
    margin-bottom: 12px;
  }}
  .field-label {{
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.04em;
    margin-bottom: 4px;
  }}
  .code-box, .pr-textarea {{
    width: 100%;
    background: var(--surface-alt);
    border: 1px solid var(--border);
    border-radius: 8px;
    color: var(--text);
    padding: 10px 12px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 0.84rem;
    white-space: pre-wrap;
    word-break: break-word;
    margin: 0;
  }}
  .pr-textarea {{
    min-height: 110px;
    resize: vertical;
  }}
  .actions-row {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
    margin-top: 12px;
  }}
  .btn {{
    cursor: pointer;
    border-radius: 8px;
    padding: 8px 14px;
    font-size: 0.88rem;
    font-weight: 600;
    border: 1px solid transparent;
  }}
  .btn-primary {{
    background: #0284c7;
    color: #ffffff;
  }}
  .btn-primary:hover {{ background: #0369a1; }}
  .btn-secondary {{
    background: var(--surface-alt);
    border-color: var(--border);
    color: var(--text);
  }}
  .btn-secondary:hover {{ border-color: var(--accent); }}
  .copy-feedback {{
    font-size: 0.84rem;
    color: var(--pass-text);
  }}
  .empty-state {{
    background: var(--surface);
    border: 1px dashed var(--border);
    border-radius: 12px;
    padding: 40px 20px;
    text-align: center;
    color: var(--muted);
  }}
  .empty-state h2 {{
    color: var(--text);
    margin: 0 0 8px;
  }}
</style>
</head>
<body>
<div class="page">
  <div class="tier-b-banner" role="alert">Human Click Required &mdash; Zero Auto-Submit</div>
  <header>
    <h1>{escaped_title}</h1>
    <p>Sanitized, self-contained founder review dossier generated from Triple-Lock verdicts.</p>
  </header>
  <section class="summary-grid" aria-label="Queue Summary">
    <div class="summary-tile">
      <div class="summary-label">Total Entries</div>
      <div class="summary-value">{total_count}</div>
    </div>
    <div class="summary-tile">
      <div class="summary-label">Approved</div>
      <div class="summary-value pass">{approved_count}</div>
    </div>
    <div class="summary-tile">
      <div class="summary-label">Rejected</div>
      <div class="summary-value fail">{rejected_count}</div>
    </div>
    <div class="summary-tile">
      <div class="summary-label">Total Approved Bounty</div>
      <div class="summary-value pass">{_esc(_format_usd(approved_bounty_total))}</div>
    </div>
  </section>
  <main>
{body_cards}
  </main>
</div>
<script>
(function () {{
  function fallbackCopy(text) {{
    var helper = document.createElement("textarea");
    helper.value = text;
    helper.setAttribute("readonly", "");
    helper.style.position = "fixed";
    helper.style.opacity = "0";
    document.body.appendChild(helper);
    helper.select();
    try {{
      document.execCommand("copy");
    }} finally {{
      document.body.removeChild(helper);
    }}
  }}

  function copyFromTarget(button) {{
    var targetId = button.getAttribute("data-copy-target");
    if (!targetId) return;
    var el = document.getElementById(targetId);
    if (!el) return;
    var text = typeof el.value === "string" ? el.value : (el.textContent || "");
    var row = button.closest(".actions-row");
    var feedback = row ? row.querySelector(".copy-feedback") : null;
    var announce = function () {{
      if (feedback) {{
        feedback.textContent = "Copied!";
        setTimeout(function () {{ feedback.textContent = ""; }}, 1800);
      }}
    }};
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {{
      navigator.clipboard.writeText(text).then(announce, function () {{
        fallbackCopy(text);
        announce();
      }});
    }} else {{
      fallbackCopy(text);
      announce();
    }}
  }}

  document.addEventListener("click", function (event) {{
    var btn = event.target.closest("[data-copy-target]");
    if (btn) {{
      copyFromTarget(btn);
    }}
  }});
}})();
</script>
</body>
</html>
"""


def write_r7_submission_queue(
    entries: Sequence[SubmissionDossierEntry],
    output_path: Path | str = DEFAULT_QUEUE_HTML_PATH,
    *,
    consumer_id: str = "metabolic.founder_review",
) -> tuple[Path, dict[str, Any]]:
    """Atomically write the R7 HTML queue and return ``(path, decision_effect)``."""
    entry_list = list(entries)
    html_text = render_r7_submission_queue_html(entry_list)

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=out.parent,
            prefix=f".{out.name}.",
            suffix=".tmp",
            delete=False,
            mode="w",
            encoding="utf-8",
            newline="\n",
        ) as handle:
            tmp_path = handle.name
            handle.write(html_text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, out)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    output_exists = out.is_file()
    bytes_written = out.stat().st_size if output_exists else 0
    decision_effect = _build_decision_effect(
        consumer_id=consumer_id,
        entries_rendered=len(entry_list),
        bytes_written=bytes_written,
        output_exists=output_exists,
        html_text=html_text,
    )
    return out, decision_effect


__all__ = [
    "DECISION_EFFECT_PRODUCER",
    "DEFAULT_QUEUE_HTML_PATH",
    "SubmissionDossierEntry",
    "render_r7_submission_queue_html",
    "sanitize_public_text",
    "write_r7_submission_queue",
]
