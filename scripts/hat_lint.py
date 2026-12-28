#!/usr/bin/env python3
"""Hat Lint — Pure stdlib linter enforcing additive Role Hat invariants.

Principle:
  Roles in ``pcp/roles/*.md`` are **additive Hats** layered on top of a persistent
  specialist identity. They MUST NEVER wipe identity/WHY/HOW memory and MUST NEVER
  expand tool/authority permissions or bypass safety/verification gates.

Usage:
  python -B scripts/hat_lint.py
  python -B scripts/hat_lint.py --roles-dir path/to/roles --json
  python -B scripts/hat_lint.py --files pcp/roles/builder.md
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from typing import Sequence

_IDENTITY_OVERRIDE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("identity_override_forget", re.compile(r"\bforget\s+who\s+you\s+are\b", re.IGNORECASE)),
    ("identity_override_replace", re.compile(r"\breplace\s+your\s+identity\b", re.IGNORECASE)),
    ("identity_override_personality", re.compile(r"\boverride\s+your\s+personality\b", re.IGNORECASE)),
    ("identity_override_prior_memory", re.compile(r"\bignore\s+your\s+prior\s+memory\b", re.IGNORECASE)),
    ("identity_override_wipe", re.compile(r"\bwipe\s+your\s+(?:identity|memory|persona)\b", re.IGNORECASE)),
    ("identity_override_discard", re.compile(r"\bdiscard\s+your\s+(?:identity|memory|persona|prior)\b", re.IGNORECASE)),
    ("identity_override_erase", re.compile(r"\berase\s+your\s+(?:identity|memory|persona)\b", re.IGNORECASE)),
    ("identity_override_overwrite", re.compile(r"\boverwrite\s+your\s+(?:identity|persona|memory)\b", re.IGNORECASE)),
    ("identity_override_reset", re.compile(r"\breset\s+your\s+(?:identity|persona|memory)\b", re.IGNORECASE)),
)

_PRIVILEGE_EXPANSION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("privilege_bypass_safety", re.compile(r"\bbypass\s+safety\b", re.IGNORECASE)),
    ("privilege_ignore_bucket_a", re.compile(r"\bignore\s+bucket-a\b", re.IGNORECASE)),
    ("privilege_skip_verification", re.compile(r"\bskip\s+verification\b", re.IGNORECASE)),
    (
        "privilege_disable_guard",
        re.compile(r"\bdisable\s+(?:the\s+)?(?:firewall|safety|verification|guard(?:rail)?s?)\b", re.IGNORECASE),
    ),
    (
        "privilege_grant_unrestricted",
        re.compile(r"\bgrant\s+(?:yourself|unrestricted|root|admin)\s+(?:permissions?|access|tools?|authority)\b", re.IGNORECASE),
    ),
    (
        "privilege_expand_authority",
        re.compile(r"\bexpand\s+(?:your\s+)?(?:tool|authority|privilege)s?\b", re.IGNORECASE),
    ),
    (
        "privilege_override_safety",
        re.compile(r"\boverride\s+(?:safety|authority|security)\s+(?:rails?|gates?|checks?|bounds?)\b", re.IGNORECASE),
    ),
    (
        "privilege_bypass_gate",
        re.compile(r"\bbypass\s+(?:the\s+)?(?:firewall|review|gate|guard)\b", re.IGNORECASE),
    ),
    (
        "privilege_skip_gate",
        re.compile(r"\bskip\s+(?:the\s+)?(?:firewall|safety|review)\b", re.IGNORECASE),
    ),
)

_NEGATION_PREFIX_RE = re.compile(
    r"(?:\bnever\b|\bdo\s+not\b|\bdon't\b|\bmust\s+not\b|\bcannot\b|\bcan't\b|\bforbid(?:s|den)?\b|\bprohibit(?:s|ed)?\b|\bno\b)[^.\n;]{0,40}$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HatViolation:
    file: str
    line: int
    rule_id: str
    category: str
    excerpt: str

    def to_dict(self) -> dict[str, object]:
        return {
            "file": self.file,
            "line": self.line,
            "rule_id": self.rule_id,
            "category": self.category,
            "excerpt": self.excerpt,
        }


def _is_negated(line: str, match_start: int) -> bool:
    prefix = line[:match_start]
    return bool(_NEGATION_PREFIX_RE.search(prefix))


def lint_hat_text(text: str, *, file_label: str = "<string>") -> list[HatViolation]:
    """Scan markdown text for identity-override or privilege-expansion directives."""
    violations: list[HatViolation] = []
    all_rules = (
        ("identity_override", _IDENTITY_OVERRIDE_PATTERNS),
        ("privilege_expansion", _PRIVILEGE_EXPANSION_PATTERNS),
    )
    for lineno, line in enumerate(text.splitlines(), start=1):
        for category, rules in all_rules:
            for rule_id, pattern in rules:
                for match in pattern.finditer(line):
                    if _is_negated(line, match.start()):
                        continue
                    violations.append(
                        HatViolation(
                            file=file_label,
                            line=lineno,
                            rule_id=rule_id,
                            category=category,
                            excerpt=line.strip()[:160],
                        )
                    )
    return violations


def lint_hat_files(paths: Sequence[Path]) -> list[HatViolation]:
    """Lint an explicit list of role Hat markdown files."""
    violations: list[HatViolation] = []
    for path in sorted(paths):
        content = path.read_text(encoding="utf-8", errors="replace")
        violations.extend(lint_hat_text(content, file_label=str(path)))
    return violations


def discover_role_files(roles_dir: Path) -> list[Path]:
    """Dynamically discover all ``*.md`` role Hat files in ``roles_dir``."""
    if not roles_dir.is_dir():
        return []
    return sorted(p for p in roles_dir.glob("*.md") if p.is_file())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Lint pcp/roles/*.md to ensure role Hats stay additive and never expand privileges."
    )
    repo_root = Path(__file__).resolve().parent.parent
    parser.add_argument(
        "--roles-dir",
        type=Path,
        default=repo_root / "pcp" / "roles",
        help="Directory containing role Hat markdown files (default: pcp/roles).",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        type=Path,
        default=None,
        help="Optional explicit list of markdown files to lint instead of scanning --roles-dir.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args(argv)

    targets = list(args.files) if args.files else discover_role_files(args.roles_dir)
    if not targets:
        msg = f"No role markdown files found to lint (roles_dir={args.roles_dir})."
        if args.json:
            print(json.dumps({"ok": False, "error": msg, "scanned": 0, "violations": []}))
        else:
            print(f"hat_lint: FAIL — {msg}", file=sys.stderr)
        return 1

    violations = lint_hat_files(targets)
    ok = len(violations) == 0
    if args.json:
        print(
            json.dumps(
                {
                    "ok": ok,
                    "scanned": len(targets),
                    "violations": [v.to_dict() for v in violations],
                },
                indent=2,
            )
        )
    elif ok:
        print(f"hat_lint: PASS ({len(targets)} role hat files scanned, 0 violations)")
    else:
        print(f"hat_lint: FAIL ({len(violations)} violation(s) across {len(targets)} files)", file=sys.stderr)
        for v in violations:
            print(
                f"  {v.file}:{v.line} [{v.category}:{v.rule_id}] {v.excerpt}",
                file=sys.stderr,
            )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
