"""Deterministic GitHub Flavored Markdown formatter for `@fractalpus` bot responses.

Pure Python 3.10+ standard library. Zero external dependencies.
"""
from __future__ import annotations

import json
from typing import Any

from .parser import BOT_MARKER

_STATUS_BADGES: dict[str, str] = {
    "ok": "OK",
    "posted": "POSTED",
    "ignored": "IGNORED",
    "denied": "DENIED",
    "blocked": "BLOCKED",
    "error": "ERROR",
}


def _md_escape(value: Any) -> str:
    text = str(value) if value is not None else ""
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def format_response_markdown(result: dict[str, Any]) -> str:
    """Format a structured bot result dictionary as deterministic GFM."""
    status = str(result.get("status") or "ok").lower()
    badge = _STATUS_BADGES.get(status, status.upper())
    command = str(result.get("command") or "none")
    authorized = bool(result.get("authorized", False))
    hygiene_passed = bool(result.get("hygiene_passed", True))
    details = result.get("details") if isinstance(result.get("details"), dict) else {}

    author = str(details.get("author") or "unknown")
    author_assoc = str(details.get("author_association") or "NONE")
    scope = str(details.get("scope") or "(repo)")
    mode = str(details.get("mode") or ("dry-run" if details.get("dry_run") else "standard"))
    reason = str(details.get("reason") or status)
    summary_text = str(details.get("summary") or f"Command `{command}` completed with status `{status}`.")

    lines: list[str] = [
        f"### Fractalpus Bot · `{badge}`",
        "",
        summary_text,
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Command | `{_md_escape(command)}` |",
        f"| Status | `{_md_escape(status)}` |",
        f"| Authorized | `{str(authorized).lower()}` |",
        f"| Hygiene | `{'passed' if hygiene_passed else 'blocked'}` |",
        f"| Author | `{_md_escape(author)}` (`{_md_escape(author_assoc)}`) |",
        f"| Scope | `{_md_escape(scope)}` |",
        f"| Mode | `{_md_escape(mode)}` |",
        "",
    ]

    findings = details.get("findings")
    if isinstance(findings, list) and findings:
        lines.append("#### Findings")
        lines.append("")
        lines.append("| Rule | Kind | Blocking | Detail |")
        lines.append("| --- | --- | --- | --- |")
        for item in findings:
            if isinstance(item, dict):
                rule = _md_escape(item.get("rule", "finding"))
                kind = _md_escape(item.get("kind", "info"))
                blocking = str(bool(item.get("blocking", False))).lower()
                msg = _md_escape(item.get("message", ""))
                lines.append(f"| `{rule}` | `{kind}` | `{blocking}` | {msg} |")
            else:
                lines.append(f"| `info` | `note` | `false` | {_md_escape(item)} |")
        lines.append("")

    checklist = details.get("checklist") or details.get("plan")
    if isinstance(checklist, list) and checklist:
        lines.append("#### Plan / Checklist")
        lines.append("")
        for entry in checklist:
            if isinstance(entry, dict):
                checked = "x" if entry.get("done") else " "
                label = str(entry.get("text") or entry.get("label") or "")
                lines.append(f"- [{checked}] {label}")
            else:
                lines.append(f"- [ ] {entry}")
        lines.append("")

    diag_payload = {
        "reason": reason,
        "triggered": bool(result.get("triggered", False)),
        "command": command,
        "status": status,
        "authorized": authorized,
        "hygiene_passed": hygiene_passed,
        "repo": details.get("repo", ""),
        "pr_number": details.get("pr_number"),
    }
    hygiene_findings = details.get("hygiene_findings")
    if isinstance(hygiene_findings, list) and hygiene_findings:
        diag_payload["hygiene_findings"] = hygiene_findings

    lines.extend([
        "<details>",
        "<summary>Diagnostics & Hygiene Details</summary>",
        "",
        "```json",
        json.dumps(diag_payload, indent=2, sort_keys=True),
        "```",
        "",
        "</details>",
        "",
        "---",
        BOT_MARKER,
    ])
    return "\n".join(lines)
