"""Deterministic remediator for ``skill_lint_s0`` SKILL.md violations.

Reuses ``fractalpus.skills_mesh.native_lint_bridge`` for detection and applies
semantics-preserving frontmatter fixes (leading brand removal, first-sentence
splitting at clause/word boundaries to stay ``<= 80`` chars, and appending the
``(Fractalpus)`` end tag). Zero invented caps; preserves body content verbatim.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from fractalpus.skills_mesh.native_lint_bridge import (
    _FIRST_SENTENCE_LIMIT,
    _REQUIRED_END_TAG,
    _first_sentence,
    _strip_wrapping_quotes,
    lint_skill_content,
    lint_skills_dir,
)

_LEADING_BRAND_RE = re.compile(r"^fractalpus\s*[:\-—–]?\s*", re.IGNORECASE)
_CLAUSE_BREAKS: tuple[str, ...] = ("; ", ": ", " — ", " – ", " - ", ", ")


def _split_long_first_sentence(text: str, limit: int = _FIRST_SENTENCE_LIMIT) -> str:
    """Split a single sentence longer than ``limit`` chars into two sentences.

    Prefers natural clause boundaries inside ``text[:limit - 1]`` and falls back
    to the last whitespace boundary, preserving the trailing semantics verbatim.
    """
    s = text.strip()
    first = _first_sentence(s)
    if len(first) <= limit:
        return s

    rest_after_first = s[len(first) :].lstrip()
    # Reserve 1 char for the terminating period.
    max_head = max(1, limit - 1)
    head_zone = first[: max_head + 1]

    split_at = -1
    for sep in _CLAUSE_BREAKS:
        idx = head_zone.rfind(sep)
        if idx > 15:
            split_at = idx
            sep_len = len(sep)
            break
    if split_at == -1:
        idx = head_zone.rfind(" ")
        if idx > 0:
            split_at = idx
            sep_len = 1
        else:
            split_at = max_head
            sep_len = 0

    head = first[:split_at].rstrip(" ,;:-—–.")
    tail = first[split_at + sep_len :].lstrip()
    if tail:
        tail = tail[0].upper() + tail[1:] if tail[0].islower() else tail
        if tail[-1] not in ".!?":
            tail += "."
    combined = f"{head}. {tail}".strip() if tail else f"{head}."
    if rest_after_first:
        combined = f"{combined} {rest_after_first}"
    return combined


def remediate_description(
    description: str,
    *,
    first_sentence_limit: int = _FIRST_SENTENCE_LIMIT,
    required_end_tag: str = _REQUIRED_END_TAG,
) -> str:
    """Remediate a SKILL.md frontmatter description without losing semantics."""
    s = " ".join(description.strip().split())
    if not s:
        return f"Skill workflow helper. {required_end_tag}"

    # Remove existing trailing tag temporarily so sentence splitting stays clean.
    has_tag = s.rstrip().endswith(required_end_tag)
    if has_tag:
        s = s.rstrip()[: -len(required_end_tag)].rstrip()

    if s.lstrip().lower().startswith("fractalpus"):
        stripped = _LEADING_BRAND_RE.sub("", s, count=1).strip()
        if stripped:
            s = stripped[0].upper() + stripped[1:]

    s = _split_long_first_sentence(s, limit=first_sentence_limit)

    if required_end_tag and not s.rstrip().endswith(required_end_tag):
        s = f"{s.rstrip()} {required_end_tag}"
    return s


def _needs_yaml_quoting(value: str) -> bool:
    """Return True when a single-line YAML scalar needs double quotes."""
    if not value:
        return False
    if value[0] in ("'", '"', "[", "{", "!", "&", "*", ">", "|", "@", "`", "%"):
        return True
    return ": " in value or " #" in value


def _format_description_line(new_desc: str, *, was_quoted: str | None) -> str:
    """Format the YAML ``description:`` line preserving clean quoting."""
    if was_quoted == '"':
        escaped = new_desc.replace("\\", "\\\\").replace('"', '\\"')
        return f'description: "{escaped}"'
    if was_quoted == "'":
        escaped = new_desc.replace("'", "''")
        return f"description: '{escaped}'"
    if _needs_yaml_quoting(new_desc):
        escaped = new_desc.replace("\\", "\\\\").replace('"', '\\"')
        return f'description: "{escaped}"'
    return f"description: {new_desc}"


def remediate_skill_content(
    content: str,
    *,
    path: str = "SKILL.md",
) -> tuple[str, list[dict[str, Any]]]:
    """Remediate frontmatter lint violations in a ``SKILL.md`` document string."""
    newline = "\r\n" if "\r\n" in content else ("\r" if "\r" in content else "\n")
    trailing_nl = content.endswith(("\r\n", "\n", "\r"))
    lines = content.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    changes: list[dict[str, Any]] = []

    if not lines or lines[0].strip() != "---":
        return content, changes

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return content, changes

    # Locate description field (single-line or folded/literal block).
    i = 1
    while i < end_idx:
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or ":" not in raw:
            i += 1
            continue
        key, _, rest = raw.partition(":")
        if key.strip() != "description":
            i += 1
            continue

        rest_stripped = rest.strip()
        if rest_stripped in (">", "|", ">-", "|-"):
            block_end = i + 1
            parts: list[str] = []
            while block_end < end_idx:
                cont = lines[block_end]
                if cont and cont[0] not in (" ", "\t"):
                    break
                parts.append(cont.strip())
                block_end += 1
            old_desc = " ".join(p for p in parts if p).strip()
            new_desc = remediate_description(old_desc)
            if new_desc != old_desc:
                new_line = _format_description_line(new_desc, was_quoted=None)
                lines[i:block_end] = [new_line]
                changes.append(
                    {
                        "path": path,
                        "field": "description",
                        "line": i + 1,
                        "before": old_desc,
                        "after": new_desc,
                    }
                )
        else:
            was_quoted: str | None = None
            if len(rest_stripped) >= 2 and rest_stripped[0] == rest_stripped[-1] and rest_stripped[0] in ('"', "'"):
                was_quoted = rest_stripped[0]
            old_desc = _strip_wrapping_quotes(rest_stripped)
            new_desc = remediate_description(old_desc)
            if new_desc != old_desc:
                lines[i] = _format_description_line(new_desc, was_quoted=was_quoted)
                changes.append(
                    {
                        "path": path,
                        "field": "description",
                        "line": i + 1,
                        "before": old_desc,
                        "after": new_desc,
                    }
                )
        break

    if not changes:
        return content, changes

    updated = newline.join(lines) + (newline if trailing_nl else "")
    return updated, changes


def remediate_skill_file(path: Path, *, apply: bool = True) -> dict[str, Any]:
    """Remediate a single ``SKILL.md`` file and re-verify with ``skill_lint_s0``."""
    original = path.read_text(encoding="utf-8")
    updated, changes = remediate_skill_content(original, path=str(path))
    if apply and changes:
        path.write_text(updated, encoding="utf-8")
    after_report = lint_skill_content(updated, path=str(path))
    return {
        "path": str(path),
        "changed": bool(changes),
        "changes": changes,
        "remaining_violations": after_report["violations"],
        "ok": after_report["ok"],
    }


def remediate_skills_dir(skills_dir: Path, *, apply: bool = True) -> dict[str, Any]:
    """Remediate all ``SKILL.md`` files under ``skills_dir``."""
    if not skills_dir.is_dir():
        return {
            "ok": True,
            "skills_dir": str(skills_dir),
            "files_checked": 0,
            "files_changed": 0,
            "remaining_violations": 0,
            "results": [],
        }

    results: list[dict[str, Any]] = []
    files_changed = 0
    remaining = 0
    for skill_file in sorted(skills_dir.rglob("SKILL.md")):
        res = remediate_skill_file(skill_file, apply=apply)
        results.append(res)
        if res["changed"]:
            files_changed += 1
        remaining += len(res["remaining_violations"])

    verify_report = lint_skills_dir(skills_dir) if apply else None
    return {
        "ok": (verify_report["ok"] if verify_report is not None else remaining == 0),
        "skills_dir": str(skills_dir),
        "files_checked": len(results),
        "files_changed": files_changed,
        "remaining_violations": (
            len(verify_report["violations"]) if verify_report is not None else remaining
        ),
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for remediating ``SKILL.md`` lint violations."""
    parser = argparse.ArgumentParser(
        description="Deterministically remediate skill_lint_s0 violations in SKILL.md files."
    )
    parser.add_argument(
        "--skills-dir",
        type=Path,
        default=Path("skills"),
        help="Path to the skills directory containing */SKILL.md files.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write remediated SKILL.md files to disk (default is dry-run).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON summary report.",
    )
    args = parser.parse_args(argv)

    summary = remediate_skills_dir(args.skills_dir, apply=args.apply)
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        mode = "applied" if args.apply else "dry-run"
        print(
            f"skill_lint_remediator ({mode}): checked={summary['files_checked']} "
            f"changed={summary['files_changed']} remaining={summary['remaining_violations']}"
        )
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
