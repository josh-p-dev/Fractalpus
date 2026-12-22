"""Deterministic CI failure classifier and sniper-brief generator.

Classifies raw CI logs or JSON failure reports into canonical failure classes,
extracts unique ``file:line`` anchors, and emits either structured JSON or a
ready-to-launch Markdown sniper brief.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any

SCHEMA_VERSION = "1.0"

FAILURE_CLASSES: tuple[str, ...] = (
    "oss_shield_pi001",
    "module_not_found",
    "sys_path_mutation",
    "lint_hygiene",
    "timeout_flake",
    "test_regression",
    "unknown",
)

# Priority-ordered rules: (failure_class, confidence, rule_name, reason, pattern)
_CLASSIFICATION_RULES: tuple[tuple[str, float, str, str, re.Pattern[str]], ...] = (
    (
        "oss_shield_pi001",
        0.95,
        "oss_shield_pi001",
        "Detected OSS-Shield PI-001 prompt-injection fixture violation.",
        re.compile(
            r"(?:\bPI-001\b|"
            r"(?:\bOSS[-_\s]?Shield\b|\boss_shield\b)[^\r\n]*(?:\bfail\w*|\berror\b|\bviolat\w*|\bblock\w*|\bdetect\w*))",
            re.IGNORECASE,
        ),
    ),
    (
        "module_not_found",
        0.95,
        "module_not_found",
        "Detected missing Python module or import failure.",
        re.compile(
            r"(?:\bModuleNotFoundError\b|ImportError:\s*No module named\b|No module named\s+['\"][^'\"]+['\"])",
            re.IGNORECASE,
        ),
    ),
    (
        "sys_path_mutation",
        0.90,
        "sys_path_mutation",
        "Detected sys.path mutation or leakage across tests.",
        re.compile(
            r"(?:sys\.path\.(?:insert|append)\s*\(|sys\.path\s+(?:was\s+)?(?:mutated|leaked|pollut\w*))",
            re.IGNORECASE,
        ),
    ),
    (
        "lint_hygiene",
        0.85,
        "lint_hygiene",
        "Detected lint, formatting, typing, or repository hygiene failure.",
        re.compile(
            r"(?:(?:[A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+:\d+(?::\d+)?\s*:?\s*\b[EFW]\d{3}\b)|"
            r"(?:\b[EFW]\d{3}\b.*(?:lint|style|format|unused|undefined|indentation))|"
            r"(?:\b(?:ruff|flake8|mypy|eslint|black|isort|hygiene)\b[^\r\n]*"
            r"(?:\bfail\w*|\berror\b|\bviolat\w*|\bforbidden\b|\bfound\s+\d+\s+(?:error|issue|problem)s?\b)))",
            re.IGNORECASE,
        ),
    ),
    (
        "timeout_flake",
        0.75,
        "timeout_flake",
        "Detected timeout, connection reset, or flaky execution symptom.",
        re.compile(
            r"(?:\bTimeoutError\b|\btimed\s+out\b|\btimeout\s+exceeded\b|"
            r"\bDeadlineExceeded\b|\bflaky\b|\bConnectionResetError\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "test_regression",
        0.70,
        "test_regression",
        "Detected test assertion or pytest failure regression.",
        re.compile(
            r"(?:\bAssertionError\b|\bFAILED\s+\S+|^\s*E\s+assert\b|"
            r"^=+\s*\d+\s+failed\b)",
            re.IGNORECASE | re.MULTILINE,
        ),
    ),
)

_TRACEBACK_ANCHOR_RE = re.compile(
    r'File\s+"([^"\r\n]+)",\s*line\s+(\d+)'
)
_PATH_LINE_ANCHOR_RE = re.compile(
    r"(?<![A-Za-z0-9_/:])((?:[A-Za-z]:[\\/])?[A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]+)*\.[A-Za-z][A-Za-z0-9_]{0,10}):(\d+)(?!\d)"
)
_TEST_ANCHOR_RE = re.compile(r"(?:^|/)tests/test_[^:/\s]+\.py$")


def _normalize_path(raw_path: str) -> str:
    return raw_path.replace("\\", "/")


def _flatten_json_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        if value:
            out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _flatten_json_strings(v, out)
    elif isinstance(value, list):
        for item in value:
            _flatten_json_strings(item, out)


def _prepare_searchable_text(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return text
        if isinstance(parsed, (dict, list)):
            parts: list[str] = []
            _flatten_json_strings(parsed, parts)
            if parts:
                return text + "\n" + "\n".join(parts)
    return text


def extract_anchors(text: str, limit: int = 20) -> list[str]:
    """Extract unique ``file:line`` anchors from tracebacks and path:line tokens."""
    if limit <= 0:
        return []

    anchors: list[str] = []
    seen: set[str] = set()

    def _add(raw_path: str, line_no: str) -> None:
        normalized = f"{_normalize_path(raw_path)}:{line_no}"
        if normalized not in seen:
            seen.add(normalized)
            anchors.append(normalized)

    for match in _TRACEBACK_ANCHOR_RE.finditer(text):
        _add(match.group(1), match.group(2))
        if len(anchors) >= limit:
            return anchors

    for match in _PATH_LINE_ANCHOR_RE.finditer(text):
        _add(match.group(1), match.group(2))
        if len(anchors) >= limit:
            return anchors

    return anchors


def _build_evidence_snippet(searchable_text: str, match: re.Match[str] | None) -> str:
    max_len = 240
    if not searchable_text.strip():
        return ""

    if match is None:
        snippet = " ".join(searchable_text.strip().split())
        return snippet[:max_len]

    line_start = searchable_text.rfind("\n", 0, match.start()) + 1
    line_end = searchable_text.find("\n", match.end())
    if line_end == -1:
        line_end = len(searchable_text)
    line = searchable_text[line_start:line_end].strip()
    if not line:
        line = searchable_text[max(0, match.start() - 40) : match.end() + 80].strip()
    if len(line) > max_len:
        return line[: max_len - 3] + "..."
    return line


def _build_verification_command(failure_class: str, anchors: list[str]) -> str:
    if failure_class == "lint_hygiene":
        for anchor in anchors:
            file_path = anchor.rsplit(":", 1)[0]
            if file_path.endswith(".py"):
                return f"ruff check {file_path}"
        return "ruff check ."

    for anchor in anchors:
        file_path = anchor.rsplit(":", 1)[0]
        if _TEST_ANCHOR_RE.search(file_path):
            return f"pytest {file_path}"

    return "pytest"


def _build_sniper_brief(
    failure_class: str,
    reason: str,
    anchors: list[str],
    verification_command: str,
) -> dict[str, Any]:
    title = f"CI triage: {failure_class}"
    slot = f"sniper_{failure_class}"
    brief_file = f".ops/shifts/{slot}/brief.md"
    sniper_files: list[str] = []
    for anchor in anchors:
        file_path = anchor.rsplit(":", 1)[0]
        if file_path and file_path not in sniper_files:
            sniper_files.append(file_path)
        if len(sniper_files) >= 3:
            break
    if not sniper_files:
        sniper_files = ["<target-file>"]
    sniper_file_flags = " ".join(f'--sniper-file "{p}"' for p in sniper_files)
    launch_command = (
        f'fractalpus bus launch-sniper --slot "{slot}" --title "{title}" '
        f'--brief-file "{brief_file}" {sniper_file_flags}'
    )
    instructions = (
        f"{reason} Focus on the extracted anchors, apply the smallest root-cause fix, "
        f"and run `{verification_command}` before pushing."
    )
    return {
        "title": title,
        "slot": slot,
        "brief_file": brief_file,
        "sniper_files": sniper_files,
        "failure_class": failure_class,
        "anchors": anchors,
        "verification_command": verification_command,
        "launch_command": launch_command,
        "instructions": instructions,
    }


def classify_failure(text: str) -> dict[str, Any]:
    """Classify a CI failure log or JSON report into a structured triage dict."""
    searchable = _prepare_searchable_text(text)
    anchors = extract_anchors(searchable)

    failure_class = "unknown"
    confidence = 0.20
    matched_rule = "fallback_unknown"
    reason = "No deterministic failure signature matched the provided CI output."
    matched: re.Match[str] | None = None

    for cls_name, cls_conf, rule_name, cls_reason, pattern in _CLASSIFICATION_RULES:
        m = pattern.search(searchable)
        if m is not None:
            failure_class = cls_name
            confidence = cls_conf
            matched_rule = rule_name
            reason = cls_reason
            matched = m
            break

    evidence_snippet = _build_evidence_snippet(searchable, matched)
    verification_command = _build_verification_command(failure_class, anchors)
    sniper_brief = _build_sniper_brief(
        failure_class=failure_class,
        reason=reason,
        anchors=anchors,
        verification_command=verification_command,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "failure_class": failure_class,
        "confidence": confidence,
        "reason": reason,
        "matched_rule": matched_rule,
        "evidence_snippet": evidence_snippet,
        "anchors": anchors,
        "verification_command": verification_command,
        "sniper_brief": sniper_brief,
    }


def format_markdown(result: dict[str, Any]) -> str:
    """Format a triage result dictionary as a ready-to-launch Markdown sniper brief."""
    brief = result.get("sniper_brief", {})
    anchors = result.get("anchors") or []
    anchor_lines = "\n".join(f"- `{anchor}`" for anchor in anchors) if anchors else "- *(none detected)*"
    snippet = result.get("evidence_snippet") or "(empty)"
    launch_command = brief.get("launch_command", "fractalpus bus launch-sniper")

    return "\n".join(
        [
            f"# {brief.get('title', 'CI Failure Triage')}",
            "",
            f"- **Failure Class:** `{result.get('failure_class', 'unknown')}`",
            f"- **Confidence:** `{result.get('confidence', 0.0):.2f}`",
            f"- **Matched Rule:** `{result.get('matched_rule', 'unknown')}`",
            f"- **Reason:** {result.get('reason', '')}",
            "",
            "## Anchors",
            anchor_lines,
            "",
            "## Evidence",
            "```text",
            snippet,
            "```",
            "",
            "## Verification",
            "```bash",
            str(result.get("verification_command", "pytest")),
            "```",
            "",
            "## Launch Sniper",
            "```bash",
            launch_command,
            "```",
            "",
        ]
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Classify CI failure logs and emit JSON or a Markdown sniper brief."
    )
    parser.add_argument(
        "input_file",
        nargs="?",
        help="Path to the CI failure log or JSON report.",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read CI failure input from standard input.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        dest="output_format",
        help="Output format (default: json).",
    )
    parser.add_argument(
        "--output",
        help="Optional path to write the rendered output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.input_file and args.stdin:
        print("Error: specify either input_file or --stdin, not both.", file=sys.stderr)
        return 2

    if not args.input_file and not args.stdin:
        print("Error: provide an input_file or pass --stdin.", file=sys.stderr)
        return 2

    if args.stdin:
        raw_text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    else:
        path = Path(args.input_file)
        if not path.exists():
            print(f"Error: input file does not exist: {path}", file=sys.stderr)
            return 2
        raw_text = path.read_text(encoding="utf-8", errors="replace")

    result = classify_failure(raw_text)
    if args.output_format == "markdown":
        rendered = format_markdown(result)
    else:
        rendered = json.dumps(result, indent=2) + "\n"

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
