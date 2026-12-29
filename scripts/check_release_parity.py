#!/usr/bin/env python3
"""Read-only release version-parity preflight check for Fractalpus.

Checks version references across present release metadata files using only the
Python standard library:
  - pyproject.toml: version = "X.Y.Z"
  - plugin.json: JSON "version": "X.Y.Z"
  - README.md: badge alt="Version: X.Y.Z" & release wheel URL
  - llms.txt: header `# Fractalpus (`X.Y.Z`)` & release wheel URL
  - docs/AGENT-SETUP.md: header `# Fractalpus (`vX.Y.Z`)` & release wheel URL
  - CHANGELOG.md: latest released heading `## [X.Y.Z]` (ignoring Unreleased)

Exit codes:
  0 — all present release version references match the expected version
  1 — one or more mismatches found (or no expected version could be determined)
  2 — no mismatches, but optional release files are missing (only with --strict-exit)

Mismatches include actionable remediation hints in human, Markdown, and JSON outputs.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

SEMVER_RE = r"\d+\.\d+\.\d+"

PYPROJECT_VERSION_RE = re.compile(
    rf'^\s*version\s*=\s*"(?P<version>{SEMVER_RE})"',
    re.MULTILINE,
)
README_BADGE_RE = re.compile(
    rf'img\s+alt="Version:\s*(?P<version>{SEMVER_RE})"',
)
_README_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\((?P<target>[^)\s]+)(?:\s+\"[^\"]*\")?\)")
_README_HTML_ATTR_RE = re.compile(r'(?:href|src)="(?P<target>[^"]+)"')
_INLINE_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`)(?:.*?)(?<!`)\1(?!`)")
_EXTERNAL_SCHEMES = ("http://", "https://", "mailto:", "tel:", "data:", "javascript:")
WHEEL_URL_RE = re.compile(
    rf"releases/download/v(?P<tag_version>{SEMVER_RE})/fractalpus-(?P<whl_version>{SEMVER_RE})-py3-none-any\.whl"
)
LLMS_HEADER_RE = re.compile(
    rf"^#\s+Fractalpus\s+\(`(?P<version>{SEMVER_RE})`\)",
    re.MULTILINE,
)
AGENT_SETUP_HEADER_RE = re.compile(
    rf"^#\s+Fractalpus\s+\(`v(?P<version>{SEMVER_RE})`\)",
    re.MULTILINE,
)
CHANGELOG_HEADING_RE = re.compile(
    r"^##\s+\[(?P<heading>[^\]]+)\]",
    re.MULTILINE,
)

CHECKED_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "plugin.json",
    "README.md",
    "llms.txt",
    "docs/AGENT-SETUP.md",
    "CHANGELOG.md",
)
LIVING_DOCS_MANIFEST_REL = "docs/LIVING_DOCS_MANIFEST.json"
LIVING_DOCS_REMEDIATION_CMD = "python -B scripts/sync_living_docs.py --write"
ADVISORY_SYNC_PENDING = "ADVISORY_SYNC_PENDING"
_INT_TOKEN_RE = re.compile(r"\d+")
_SEMVER_FINDALL_RE = re.compile(SEMVER_RE)
MAX_ADDITIVE_COUNT_DELTA = 25
_LLMS_ADDITIVE_COUNT_IDS = frozenset(
    {
        "top_level_cli_heading",
        "top_level_cli_commands",
        "bundled_skills_heading",
        "bundled_skills",
        "live_scripts_count",
        "live_scripts",
        "core_python_modules",
        "test_files",
        "pcp_core_roles_bullet",
    }
)
_DRIFT_EXCLUDED_PREFIXES = ("docs/reports/", "docs/archive/", "docs/experiments/")
_DRIFT_CLI_COUNT_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(\d+)\s+top-level\s+`fractalpus`\s+commands\b", re.IGNORECASE),
    re.compile(r"\bAll\s+(\d+)\s+Top-Level\s+Commands\b", re.IGNORECASE),
    re.compile(r"^##\s+(\d+)\s+Top-Level\s+CLI\s+Commands\b", re.MULTILINE),
)
_DRIFT_SNIPER_KV_RE = re.compile(
    r"`?(?:(?:adaptive_topology|topology)\.)?sniper_max_files`?\s*[:=]\s*`?10\b",
    re.IGNORECASE,
)
_DRIFT_SNIPER_LEQ_RE = re.compile(r"(?:<=|≤)\s*10\b")
_DRIFT_SNIPER_HISTORICAL_RE = re.compile(r"(?:v3\.1\.0|Wave\s+4|#1596|\bL-4\b)", re.IGNORECASE)
_DRIFT_AUTOGEN_BLOCK_RE = re.compile(
    r"<!--\s*FRACTALPUS:AUTOGEN(?::[A-Z0-9_]+)?:START(?:\s+[^>]*)?\s*-->.*?"
    r"<!--\s*FRACTALPUS:AUTOGEN(?::[A-Z0-9_]+)?:END(?:\s+[^>]*)?\s*-->",
    re.DOTALL,
)
_DRIFT_STALE_MODEL_RE = re.compile(
    r"\b(gemini-3\.1-pro|gemini-2\.5-pro|gemini-2\.5-flash|claude-sonnet-[a-z0-9._-]+|gpt-5\.[0-9][a-z0-9._-]*|gemini-hydrogen[a-z0-9._-]*)\b",
    re.IGNORECASE,
)
_DRIFT_MODEL_EXEMPT_LINE_RE = re.compile(
    r"(?:\bbanned_models\b|\buniversal_substrings\b|\bban(?:ned|ning|s)?\b|\bnever\b|\bdo\s+not\b|\bdon't\b|"
    r"\bforbidden\b|\bprohibit(?:ed|s)?\b|\bdeprecated\b|\breplaced\b|\blegacy\b|\binstead\s+of\b|"
    r"\bremoved\b|\bdisallowed\b|\bavoid\b|\bpeer_reviewers\b|(?<![A-Za-z0-9_.-])codex\b|\bclaude_code\b|"
    r"\bcross-family\b|\bopt-in\b|\bpeer\s+reviewer)",
    re.IGNORECASE,
)
_DRIFT_PEER_REVIEWER_CONTEXT_RE = re.compile(
    r"(?:\bpeer_reviewers\b|\bpeer\s+reviewer|\bcross-family\b|\bclaude_code\b|(?<![A-Za-z0-9_.-])codex\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VersionFinding:
    file: str
    label: str
    line: int
    found: str
    expected: str | None = None


def _line_number(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _extract_pyproject(text: str) -> list[VersionFinding]:
    findings: list[VersionFinding] = []
    for match in PYPROJECT_VERSION_RE.finditer(text):
        findings.append(
            VersionFinding(
                file="pyproject.toml",
                label="project.version",
                line=_line_number(text, match.start()),
                found=match.group("version"),
            )
        )
        break
    return findings


def _extract_plugin_json(text: str) -> list[VersionFinding]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return [
            VersionFinding(
                file="plugin.json",
                label="json.parse_error",
                line=exc.lineno or 1,
                found=f"invalid-json: {exc.msg}",
            )
        ]
    version = data.get("version")
    if not isinstance(version, str):
        return []
    line = 1
    match = re.search(r'"version"\s*:', text)
    if match:
        line = _line_number(text, match.start())
    return [
        VersionFinding(
            file="plugin.json",
            label="json.version",
            line=line,
            found=version,
        )
    ]


def _extract_wheel_urls(rel_path: str, text: str) -> list[VersionFinding]:
    findings: list[VersionFinding] = []
    for match in WHEEL_URL_RE.finditer(text):
        line = _line_number(text, match.start())
        tag_ver = match.group("tag_version")
        whl_ver = match.group("whl_version")
        if tag_ver == whl_ver:
            findings.append(
                VersionFinding(
                    file=rel_path,
                    label="wheel_url",
                    line=line,
                    found=tag_ver,
                )
            )
        else:
            findings.append(
                VersionFinding(
                    file=rel_path,
                    label="wheel_url.tag",
                    line=line,
                    found=tag_ver,
                )
            )
            findings.append(
                VersionFinding(
                    file=rel_path,
                    label="wheel_url.filename",
                    line=line,
                    found=whl_ver,
                )
            )
    return findings


def _extract_readme(text: str) -> list[VersionFinding]:
    findings: list[VersionFinding] = []
    for match in README_BADGE_RE.finditer(text):
        findings.append(
            VersionFinding(
                file="README.md",
                label="badge",
                line=_line_number(text, match.start()),
                found=match.group("version"),
            )
        )
    findings.extend(_extract_wheel_urls("README.md", text))
    return findings


def _extract_llms(text: str) -> list[VersionFinding]:
    findings: list[VersionFinding] = []
    for match in LLMS_HEADER_RE.finditer(text):
        findings.append(
            VersionFinding(
                file="llms.txt",
                label="header",
                line=_line_number(text, match.start()),
                found=match.group("version"),
            )
        )
        break
    findings.extend(_extract_wheel_urls("llms.txt", text))
    return findings


def _extract_agent_setup(text: str) -> list[VersionFinding]:
    findings: list[VersionFinding] = []
    for match in AGENT_SETUP_HEADER_RE.finditer(text):
        findings.append(
            VersionFinding(
                file="docs/AGENT-SETUP.md",
                label="header",
                line=_line_number(text, match.start()),
                found=match.group("version"),
            )
        )
        break
    findings.extend(_extract_wheel_urls("docs/AGENT-SETUP.md", text))
    return findings


def _extract_changelog(text: str) -> list[VersionFinding]:
    for match in CHANGELOG_HEADING_RE.finditer(text):
        heading = match.group("heading").strip()
        if heading.lower() == "unreleased":
            continue
        if re.fullmatch(SEMVER_RE, heading):
            return [
                VersionFinding(
                    file="CHANGELOG.md",
                    label="latest_release_heading",
                    line=_line_number(text, match.start()),
                    found=heading,
                )
            ]
    return []


EXTRACTORS = {
    "pyproject.toml": _extract_pyproject,
    "plugin.json": _extract_plugin_json,
    "README.md": _extract_readme,
    "llms.txt": _extract_llms,
    "docs/AGENT-SETUP.md": _extract_agent_setup,
    "CHANGELOG.md": _extract_changelog,
}


def _load_sibling_loader() -> ModuleType:
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    spec = importlib.util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load sibling loader from {loader_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


def _normalize_line_number(value: Any) -> int:
    try:
        return max(1, int(value or 1))
    except (TypeError, ValueError):
        return 1


def _normalize_living_doc_label(
    raw_label: Any,
    *,
    default: str,
    is_manifest_error: bool = False,
) -> str:
    label = str(raw_label or "").strip()
    if is_manifest_error or label in {
        "manifest_or_facts_error",
        "manifest_error",
        "living_doc.manifest_error",
    }:
        return "living_doc.manifest_error"
    if not label:
        return default
    if label.startswith("living_doc."):
        return label
    return f"living_doc.{label}"


def _living_doc_error_mismatch(baseline: str | None, found: str) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "file": LIVING_DOCS_MANIFEST_REL,
        "label": "living_doc.manifest_error",
        "line": 1,
        "found": found,
        "expected": baseline,
    }
    entry["hint"] = _remediation_hint(entry)
    return entry


def _check_living_docs_parity(
    repo_root: Path,
    baseline: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    try:
        loader = _load_sibling_loader()
        sync_mod = loader.load_sibling_module(
            "sync_living_docs",
            base_dir=Path(__file__).resolve().parent,
        )
        living_result = sync_mod.check_living_docs(repo_root, expected_version=baseline)
    except Exception as exc:
        return [], [_living_doc_error_mismatch(baseline, str(exc))]

    if not isinstance(living_result, dict):
        return [], [_living_doc_error_mismatch(baseline, "living docs check returned error")]

    ld_matches: list[dict[str, Any]] = []
    ld_mismatches: list[dict[str, Any]] = []
    has_error_status = living_result.get("status") == "error"

    raw_matches = living_result.get("matches", [])
    if isinstance(raw_matches, list):
        for item in raw_matches:
            if not isinstance(item, dict):
                continue
            ld_matches.append(
                {
                    "file": str(item.get("file", LIVING_DOCS_MANIFEST_REL)),
                    "label": _normalize_living_doc_label(
                        item.get("label"),
                        default="living_doc.match",
                    ),
                    "line": _normalize_line_number(item.get("line", 1)),
                    "found": str(item.get("found", "")),
                    "expected": item.get("expected", baseline),
                }
            )

    raw_mismatches = living_result.get("mismatches", [])
    if isinstance(raw_mismatches, list):
        for item in raw_mismatches:
            if not isinstance(item, dict):
                continue
            file_val = str(item.get("file", LIVING_DOCS_MANIFEST_REL))
            entry: dict[str, Any] = {
                "file": file_val,
                "label": _normalize_living_doc_label(
                    item.get("label"),
                    default="living_doc.mismatch",
                    is_manifest_error=(
                        has_error_status and file_val == LIVING_DOCS_MANIFEST_REL
                    ),
                ),
                "line": _normalize_line_number(item.get("line", 1)),
                "found": str(item.get("found", "")),
                "expected": item.get("expected", baseline),
            }
            raw_hint = str(item.get("hint") or "").strip()
            if raw_hint and LIVING_DOCS_REMEDIATION_CMD in raw_hint:
                entry["hint"] = raw_hint
            elif raw_hint:
                entry["hint"] = f"{raw_hint} — Run: {LIVING_DOCS_REMEDIATION_CMD}"
            else:
                entry["hint"] = _remediation_hint(entry)
            if isinstance(item.get("_actual_block"), str) and isinstance(
                item.get("_expected_block"), str
            ):
                entry["_actual_block"] = item["_actual_block"]
                entry["_expected_block"] = item["_expected_block"]
            ld_mismatches.append(entry)

    has_nonzero_without_mismatches = (
        living_result.get("exit_code", 0) != 0 and not ld_mismatches
    )
    if (has_error_status or has_nonzero_without_mismatches) and not ld_mismatches:
        err_msg = str(
            living_result.get("error")
            or living_result.get("message")
            or "living docs check returned error"
        )
        ld_mismatches.append(_living_doc_error_mismatch(baseline, err_msg))

    return ld_matches, ld_mismatches


def _collect_freshness_doc_paths(repo_root: Path) -> list[str]:
    """Return sorted unique existing repo-relative POSIX doc paths for freshness checks."""
    paths: set[str] = set()
    if (repo_root / "README.md").is_file():
        paths.add("README.md")
    docs_dir = repo_root / "docs"
    if docs_dir.is_dir():
        for entry in sorted(docs_dir.iterdir()):
            if entry.is_file() and entry.suffix.lower() == ".md":
                rel = entry.relative_to(repo_root).as_posix()
                if not rel.startswith("docs/reports/"):
                    paths.add(rel)
    cul_readme = repo_root / "docs" / "ghost-hands" / "README.md"
    if cul_readme.is_file():
        paths.add("docs/ghost-hands/README.md")
    return sorted(paths)


def _strip_inline_code_spans(line: str) -> str:
    """Remove Markdown inline code spans (single or multi-backtick) from a line."""
    return _INLINE_CODE_SPAN_RE.sub("", line)


def _check_doc_relative_links(
    repo_root: Path,
    rel_path: str,
    text: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify that relative file links in a Markdown doc resolve inside repo_root."""
    matches: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []
    norm_rel = rel_path.replace("\\", "/")
    is_readme = norm_rel == "README.md"
    ok_label = "readme.relative_link" if is_readme else "doc.relative_link"
    fail_label = "readme.broken_relative_link" if is_readme else "doc.broken_relative_link"
    repo_root_resolved = repo_root.resolve()
    base_dir = (repo_root / norm_rel).parent

    in_fence = False
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        scan_line = _strip_inline_code_spans(raw_line)
        targets: list[str] = []
        for pattern in (_README_MD_LINK_RE, _README_HTML_ATTR_RE):
            for match in pattern.finditer(scan_line):
                targets.append(match.group("target").strip())
        for raw_target in targets:
            if not raw_target or raw_target.startswith("#"):
                continue
            lower = raw_target.lower()
            if lower.startswith(_EXTERNAL_SCHEMES):
                continue
            rel_part = raw_target.split("#", 1)[0].split("?", 1)[0].strip()
            if not rel_part:
                continue
            resolved = (base_dir / rel_part).resolve()
            try:
                resolved.relative_to(repo_root_resolved)
                inside_repo = True
            except ValueError:
                inside_repo = False
            if inside_repo and resolved.exists():
                matches.append(
                    {
                        "file": norm_rel,
                        "label": ok_label,
                        "line": line_no,
                        "found": raw_target,
                        "expected": rel_part,
                    }
                )
            else:
                entry: dict[str, Any] = {
                    "file": norm_rel,
                    "label": fail_label,
                    "line": line_no,
                    "found": raw_target,
                    "expected": "existing repo path",
                }
                entry["hint"] = _remediation_hint(entry)
                mismatches.append(entry)
    return matches, mismatches


def _check_readme_relative_links(
    repo_root: Path,
    text: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify that relative file links in README.md resolve to existing repo paths."""
    return _check_doc_relative_links(repo_root, "README.md", text)


def _check_doc_jev_honesty(
    repo_root: Path,
    doc_paths: list[str],
    *,
    skip_files: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Scan non-manifest docs against truth-invariant patterns from ``sync_living_docs``."""
    mismatches: list[dict[str, Any]] = []
    norm_skip = {p.replace("\\", "/") for p in skip_files}
    targets = [
        p.replace("\\", "/")
        for p in doc_paths
        if not p.replace("\\", "/").startswith("docs/reports/")
        and p.replace("\\", "/") not in norm_skip
    ]
    if not targets:
        return [], []

    try:
        loader = _load_sibling_loader()
        sync_mod = loader.load_sibling_module(
            "sync_living_docs",
            base_dir=Path(__file__).resolve().parent,
        )
        load_patterns = getattr(sync_mod, "load_truth_invariant_patterns", None)
        if not callable(load_patterns):
            return [], []
        patterns = load_patterns(repo_root)
    except Exception:
        return [], []

    if not patterns:
        return [], []

    for rel_path in targets:
        file_path = repo_root / rel_path
        if not file_path.is_file():
            continue
        text = file_path.read_text(encoding="utf-8")
        for rule_id, compiled_re, reason in patterns:
            for match in compiled_re.finditer(text):
                entry: dict[str, Any] = {
                    "file": rel_path,
                    "label": f"doc.truth_invariant.{rule_id}",
                    "line": _line_number(text, match.start()),
                    "found": match.group(0),
                    "expected": "no forbidden phrase",
                }
                base_hint = _remediation_hint(entry)
                if reason:
                    entry["hint"] = f"{base_hint} ({reason})"
                else:
                    entry["hint"] = base_hint
                mismatches.append(entry)
    return [], mismatches


def _read_config_sniper_max_files(repo_root: Path) -> int | None:
    """Read integer sniper_max_files from fractalpus.config.json if present."""
    cfg_path = repo_root / "fractalpus.config.json"
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    for section in ("topology", "adaptive_topology"):
        sec = data.get(section)
        if isinstance(sec, dict):
            val = sec.get("sniper_max_files")
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                return val
    return None


def _strip_autogen_blocks_preserving_lines(text: str) -> str:
    """Replace autogen block contents with matching newline counts so line numbers stay exact."""
    return _DRIFT_AUTOGEN_BLOCK_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)


def _check_living_doc_drift_guards(
    repo_root: Path,
    doc_paths: list[str],
    strict_mode: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fail-closed drift guards across living docs (CLI counts, sniper_max_files, stale models)."""
    matches: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []

    candidate_set: set[str] = {p.replace("\\", "/") for p in doc_paths}
    for extra in ("README.md", "llms.txt", "rules/AGENTS.md"):
        if (repo_root / extra).is_file():
            candidate_set.add(extra)

    scan_paths = sorted(
        p
        for p in candidate_set
        if p != "CHANGELOG.md"
        and not p.startswith(_DRIFT_EXCLUDED_PREFIXES)
        and (repo_root / p).is_file()
    )
    if not scan_paths:
        return matches, mismatches

    live_cli_count = 0
    try:
        loader = _load_sibling_loader()
        sync_mod = loader.load_sibling_module(
            "sync_living_docs",
            base_dir=Path(__file__).resolve().parent,
        )
        discover_fn = getattr(sync_mod, "discover_top_level_cli_commands", None)
        if callable(discover_fn):
            live_cli_count = len(discover_fn(repo_root))
    except Exception:
        live_cli_count = 0

    cfg_sniper_max_files = _read_config_sniper_max_files(repo_root)
    cli_count_occurrences: list[tuple[str, int, int, str]] = []

    for rel_path in scan_paths:
        file_path = repo_root / rel_path
        try:
            text = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        # 1. Collect explicit CLI count claims (outside fenced code blocks).
        in_fence = False
        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            stripped = raw_line.lstrip()
            if stripped.startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for pat in _DRIFT_CLI_COUNT_RES:
                for m in pat.finditer(raw_line):
                    try:
                        count_val = int(m.group(1))
                    except ValueError:
                        continue
                    cli_count_occurrences.append((rel_path, line_no, count_val, m.group(0)))

        # 2. Stale sniper_max_files (when fractalpus.config.json sets sniper_max_files > 10).
        if cfg_sniper_max_files is not None and cfg_sniper_max_files > 10:
            for line_no, raw_line in enumerate(text.splitlines(), start=1):
                if _DRIFT_SNIPER_HISTORICAL_RE.search(raw_line):
                    continue
                hit_text: str | None = None
                kv_match = _DRIFT_SNIPER_KV_RE.search(raw_line)
                if kv_match:
                    hit_text = kv_match.group(0)
                elif "sniper" in raw_line.lower():
                    leq_match = _DRIFT_SNIPER_LEQ_RE.search(raw_line)
                    if leq_match:
                        hit_text = leq_match.group(0)
                if hit_text is not None:
                    entry: dict[str, Any] = {
                        "file": rel_path,
                        "label": "doc.drift.stale_sniper_max_files",
                        "line": line_no,
                        "found": hit_text,
                        "expected": f"sniper_max_files: {cfg_sniper_max_files}",
                    }
                    entry["hint"] = _remediation_hint(entry)
                    mismatches.append(entry)

        # 3. Outdated pre-Rev-40 model defaults outside autogen blocks (skip docs/PEER-REVIEWERS.md).
        if rel_path != "docs/PEER-REVIEWERS.md":
            stripped_text = _strip_autogen_blocks_preserving_lines(text)
            in_fence = False
            fence_is_peer_ctx = False
            recent_peer_ctx = False
            for line_no, raw_line in enumerate(stripped_text.splitlines(), start=1):
                line_s = raw_line.lstrip()
                if line_s.startswith(("```", "~~~")):
                    if not in_fence:
                        in_fence = True
                        fence_is_peer_ctx = recent_peer_ctx
                    else:
                        in_fence = False
                        fence_is_peer_ctx = False
                    continue
                if in_fence:
                    if _DRIFT_PEER_REVIEWER_CONTEXT_RE.search(raw_line):
                        fence_is_peer_ctx = True
                    if fence_is_peer_ctx:
                        continue
                else:
                    if _DRIFT_PEER_REVIEWER_CONTEXT_RE.search(raw_line):
                        recent_peer_ctx = True
                    elif line_s.startswith("#"):
                        recent_peer_ctx = False

                if _DRIFT_MODEL_EXEMPT_LINE_RE.search(raw_line):
                    continue
                for model_match in _DRIFT_STALE_MODEL_RE.finditer(raw_line):
                    entry = {
                        "file": rel_path,
                        "label": "doc.drift.stale_model_default",
                        "line": line_no,
                        "found": model_match.group(1),
                        "expected": "Rev 40 QualityMaxx model defaults (fractalpus.config.json)",
                    }
                    entry["hint"] = _remediation_hint(entry)
                    mismatches.append(entry)

    # Evaluate collected CLI count occurrences for contradictions / regressions / strict drift.
    distinct_counts = {val for _, _, val, _ in cli_count_occurrences}
    has_contradiction = len(distinct_counts) > 1
    for rel_path, line_no, count_val, matched_text in cli_count_occurrences:
        is_regression = live_cli_count > 0 and count_val > live_cli_count
        is_strict_mismatch = strict_mode and live_cli_count > 0 and count_val != live_cli_count
        if has_contradiction or is_regression or is_strict_mismatch:
            expected_desc = (
                f"{live_cli_count} top-level CLI commands"
                if live_cli_count > 0
                else f"consistent CLI count across docs (found {sorted(distinct_counts)})"
            )
            entry = {
                "file": rel_path,
                "label": "doc.drift.contradictory_cli_count",
                "line": line_no,
                "found": matched_text,
                "expected": expected_desc,
            }
            entry["hint"] = _remediation_hint(entry)
            mismatches.append(entry)

    return matches, mismatches


def _resolve_strict_mode(strict: bool | None = None) -> bool:
    """Resolve whether strict exact living-docs parity is enforced.

    Strict mode is enabled when ``strict=True`` (e.g. ``--strict``) or
    ``FRACTALPUS_STRICT_DOC_PARITY`` is truthy. Automated tag releases
    (``GITHUB_REF_TYPE=tag``) allow bounded concurrent-swarm additive count
    drift (``<= MAX_ADDITIVE_COUNT_DELTA``) via ``ADVISORY_SYNC_PENDING`` while
    still hard-failing on version mismatches, overstated counts, config/model
    drift, and ``> MAX_ADDITIVE_COUNT_DELTA`` drift.
    """
    if strict is not None:
        return bool(strict)
    env_strict = os.environ.get("FRACTALPUS_STRICT_DOC_PARITY", "").strip().lower()
    return env_strict in {"1", "true", "yes", "on"}


def _check_additive_line_pair(
    found: str,
    expected: str,
    *,
    max_delta: int = MAX_ADDITIVE_COUNT_DELTA,
) -> tuple[bool, bool]:
    """Validate one doc-vs-live line pair for monotonic additive capability count drift.

    Returns ``(is_valid, has_increase)`` where ``is_valid`` is True iff the two lines
    are identical or differ solely in integer capability counts with zero regressions
    (``live < doc``), bounded concurrent-merge drift (``live - doc <= max_delta``),
    and identical SemVer tokens.
    """
    if found == expected:
        return True, False
    if (
        not found
        or not expected
        or found in {"<missing>", "<EOF>"}
        or expected in {"<missing>", "<EOF>"}
    ):
        return False, False

    # Never relax SemVer version mismatches.
    if _SEMVER_FINDALL_RE.findall(found) != _SEMVER_FINDALL_RE.findall(expected):
        return False, False

    # Non-numeric text must be identical; only integer capability counts may differ.
    if _INT_TOKEN_RE.sub("\x00", found) != _INT_TOKEN_RE.sub("\x00", expected):
        return False, False

    doc_counts = [int(tok) for tok in _INT_TOKEN_RE.findall(found)]
    live_counts = [int(tok) for tok in _INT_TOKEN_RE.findall(expected)]
    if not doc_counts or len(doc_counts) != len(live_counts):
        return False, False

    # Fail closed on any capability count regression (live < doc).
    if any(live < doc for doc, live in zip(doc_counts, live_counts)):
        return False, False

    # Fail closed on extreme un-synced additive drift (live - doc > max_delta).
    if any((live - doc) > max_delta for doc, live in zip(doc_counts, live_counts)):
        return False, False

    return True, any(live > doc for doc, live in zip(doc_counts, live_counts))


_DETAILS_SECTION_HEADER_RE = re.compile(r"^(-\s+\*\*[^*]+\*\*:?)\s+(.+)$")
_INVENTORY_TOKEN_LIST_RE = re.compile(r"`[^`]+`(?:\s+·\s+`[^`]+`)*")
_BACKTICK_TOKEN_RE = re.compile(r"`([^`]+)`")


def _parse_details_inventory(
    inner_lines: list[str],
) -> tuple[str, list[tuple[str, set[str]]]] | None:
    """Parse ``<details>...</details>`` inner lines into ``(summary, [(header, tokens), ...])``."""
    summary: str | None = None
    sections: list[tuple[str, set[str]]] = []

    for raw_line in inner_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        if summary is None:
            if not (stripped.startswith("<summary>") and stripped.endswith("</summary>")):
                return None
            summary = stripped
            continue

        header_match = _DETAILS_SECTION_HEADER_RE.match(stripped)
        if header_match:
            header = header_match.group(1)
            rest = header_match.group(2).strip()
            if not _INVENTORY_TOKEN_LIST_RE.fullmatch(rest):
                return None
            tokens = set(_BACKTICK_TOKEN_RE.findall(rest))
            if not tokens:
                return None
            sections.append((header, tokens))
            continue

        if sections and raw_line[:1].isspace() and _INVENTORY_TOKEN_LIST_RE.fullmatch(stripped):
            tokens = set(_BACKTICK_TOKEN_RE.findall(stripped))
            if not tokens:
                return None
            sections[-1][1].update(tokens)
            continue

        return None

    if summary is None or not sections:
        return None
    return summary, sections


def _check_additive_details_inner(
    actual_inner: list[str],
    expected_inner: list[str],
) -> tuple[bool, bool]:
    """Validate monotonic additive inventory updates inside a ``<details>`` block."""
    actual_parsed = _parse_details_inventory(actual_inner)
    expected_parsed = _parse_details_inventory(expected_inner)
    if actual_parsed is None or expected_parsed is None:
        return False, False

    actual_summary, actual_sections = actual_parsed
    expected_summary, expected_sections = expected_parsed

    saw_increase = False
    valid_summary, inc_summary = _check_additive_line_pair(actual_summary, expected_summary)
    if not valid_summary:
        return False, False
    if inc_summary:
        saw_increase = True

    if len(actual_sections) != len(expected_sections):
        return False, False

    for (a_hdr, a_tokens), (e_hdr, e_tokens) in zip(actual_sections, expected_sections):
        valid_hdr, inc_hdr = _check_additive_line_pair(a_hdr, e_hdr)
        if not valid_hdr:
            return False, False
        if inc_hdr:
            saw_increase = True
        if not (a_tokens <= e_tokens):
            return False, False
        if (len(e_tokens) - len(a_tokens)) > MAX_ADDITIVE_COUNT_DELTA:
            return False, False
        if len(e_tokens) > len(a_tokens):
            saw_increase = True

    return True, saw_increase


def _split_details_block(
    lines: list[str],
) -> tuple[list[str], str, list[str], str, list[str]] | None:
    """Split lines into ``(before, open_tag, inner, close_tag, after)`` if one ``<details>`` exists."""
    start_indices = [idx for idx, line in enumerate(lines) if line.strip() == "<details>"]
    end_indices = [idx for idx, line in enumerate(lines) if line.strip() == "</details>"]
    if len(start_indices) != 1 or len(end_indices) != 1:
        return None
    start_idx, end_idx = start_indices[0], end_indices[0]
    if end_idx <= start_idx:
        return None
    return (
        lines[:start_idx],
        lines[start_idx],
        lines[start_idx + 1 : end_idx],
        lines[end_idx],
        lines[end_idx + 1 :],
    )


def _is_additive_capability_count_drift(item: dict[str, Any]) -> bool:
    """Return True iff *item* is a monotonic additive numeric count drift.

    Feature PRs that add drop-in commands/skills/roles/scripts/modules should not
    serialize on ``README.md`` / ``docs/ARCHITECTURE.md`` / ``llms.txt`` count blocks.
    Version mismatches, missing/malformed markers, broken links, non-numeric
    diffs, non-capability config drifts, and capability count regressions
    (``live < doc``) always return False.
    """
    label = str(item.get("label") or "")
    parts = label.split(".")
    if len(parts) != 3 or parts[0] != "living_doc":
        return False
    if parts[1] == "llms":
        if parts[2] not in _LLMS_ADDITIVE_COUNT_IDS:
            return False
    elif parts[1] not in {"autogen", "version_replacement"}:
        return False

    actual_block = item.get("_actual_block")
    expected_block = item.get("_expected_block")
    if isinstance(actual_block, str) and isinstance(expected_block, str):
        if not actual_block or not expected_block:
            return False
        actual_lines = actual_block.splitlines()
        expected_lines = expected_block.splitlines()
        if not actual_lines or not expected_lines:
            return False

        actual_split = _split_details_block(actual_lines)
        expected_split = _split_details_block(expected_lines)
        if actual_split is not None and expected_split is not None:
            a_before, a_open, a_inner, a_close, a_after = actual_split
            e_before, e_open, e_inner, e_close, e_after = expected_split
            if (
                a_open != e_open
                or a_close != e_close
                or len(a_before) != len(e_before)
                or len(a_after) != len(e_after)
            ):
                return False
            saw_increase = False
            for a_line, e_line in list(zip(a_before, e_before)) + list(zip(a_after, e_after)):
                valid, increased = _check_additive_line_pair(a_line, e_line)
                if not valid:
                    return False
                if increased:
                    saw_increase = True
            valid_inner, inc_inner = _check_additive_details_inner(a_inner, e_inner)
            if not valid_inner:
                return False
            if inc_inner:
                saw_increase = True
            return saw_increase

        if len(actual_lines) != len(expected_lines):
            return False
        saw_increase = False
        for a_line, e_line in zip(actual_lines, expected_lines):
            valid, increased = _check_additive_line_pair(a_line, e_line)
            if not valid:
                return False
            if increased:
                saw_increase = True
        return saw_increase

    found = item.get("found")
    expected = item.get("expected")
    if not isinstance(found, str) or not isinstance(expected, str):
        return False
    if not found or not expected:
        return False

    valid, increased = _check_additive_line_pair(found, expected)
    return valid and increased


def check_release_parity(
    repo_root: Path,
    expected_version: str | None = None,
    strict_exit: bool = False,
    strict: bool | None = None,
) -> dict[str, Any]:
    """Scan release files under *repo_root* and compare versions."""
    strict_mode = _resolve_strict_mode(strict)
    all_findings: list[VersionFinding] = []
    missing_files: list[str] = []

    for rel_path in CHECKED_FILES:
        file_path = repo_root / rel_path
        if not file_path.is_file():
            missing_files.append(rel_path)
            continue
        text = file_path.read_text(encoding="utf-8")
        extractor = EXTRACTORS[rel_path]
        all_findings.extend(extractor(text))

    baseline = expected_version
    if baseline is None:
        for f in all_findings:
            if f.file == "pyproject.toml" and f.label == "project.version":
                baseline = f.found
                break
    if baseline is None and all_findings:
        baseline = all_findings[0].found

    matches: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []

    for finding in all_findings:
        enriched = VersionFinding(
            file=finding.file,
            label=finding.label,
            line=finding.line,
            found=finding.found,
            expected=baseline,
        )
        if baseline is not None and finding.found == baseline:
            matches.append(asdict(enriched))
        else:
            entry = asdict(enriched)
            entry["hint"] = _remediation_hint(entry)
            mismatches.append(entry)

    freshness_doc_paths = _collect_freshness_doc_paths(repo_root)
    for rel_doc in freshness_doc_paths:
        doc_path = repo_root / rel_doc
        if not doc_path.is_file():
            continue
        rl_matches, rl_mismatches = _check_doc_relative_links(
            repo_root, rel_doc, doc_path.read_text(encoding="utf-8")
        )
        matches.extend(rl_matches)
        mismatches.extend(rl_mismatches)

    manifest_scanned_files: set[str] = set()
    advisories: list[dict[str, Any]] = []
    manifest_path = repo_root / LIVING_DOCS_MANIFEST_REL
    if manifest_path.is_file() or manifest_path.is_symlink():
        ld_matches, ld_mismatches = _check_living_docs_parity(repo_root, baseline)
        matches.extend(ld_matches)
        for item in ld_matches:
            file_val = str(item.get("file", "")).replace("\\", "/")
            if file_val:
                manifest_scanned_files.add(file_val)
        for item in ld_mismatches:
            file_val = str(item.get("file", "")).replace("\\", "/")
            if file_val:
                manifest_scanned_files.add(file_val)
            is_additive = not strict_mode and _is_additive_capability_count_drift(item)
            public_item = {k: v for k, v in item.items() if not str(k).startswith("_")}
            if is_additive:
                public_item["code"] = ADVISORY_SYNC_PENDING
                advisories.append(public_item)
            else:
                mismatches.append(public_item)

    ti_matches, ti_mismatches = _check_doc_jev_honesty(
        repo_root, freshness_doc_paths, skip_files=manifest_scanned_files
    )
    matches.extend(ti_matches)
    mismatches.extend(ti_mismatches)

    dg_matches, dg_mismatches = _check_living_doc_drift_guards(
        repo_root, freshness_doc_paths, strict_mode
    )
    matches.extend(dg_matches)
    mismatches.extend(dg_mismatches)

    if baseline is None or mismatches:
        status = "mismatch"
        exit_code = 1
    elif strict_exit and missing_files:
        status = "warning"
        exit_code = 2
    else:
        status = "ok"
        exit_code = 0
    return {
        "status": status,
        "exit_code": exit_code,
        "strict": strict_mode,
        "expected_version": baseline,
        "summary": {
            "total_checked": len(matches) + len(mismatches) + len(advisories),
            "matches": len(matches),
            "mismatches": len(mismatches),
            "advisories": len(advisories),
            "missing_files": len(missing_files),
            "exit_code": exit_code,
        },
        "matches": matches,
        "mismatches": mismatches,
        "advisories": advisories,
        "missing_files": missing_files,
    }


def _remediation_hint(item: dict[str, Any]) -> str:
    label = item.get("label", "")
    file_name = item.get("file", "")
    expected = item.get("expected")

    if label == "json.parse_error":
        return "Fix invalid JSON syntax in plugin.json"
    if label == "readme.broken_relative_link":
        return f"Fix or remove broken relative link '{item.get('found', '')}' in README.md"
    if label == "doc.broken_relative_link":
        return f"Fix or remove broken relative link '{item.get('found', '')}' in {file_name}"
    if label.startswith("doc.truth_invariant."):
        return (
            f"Replace or remove forbidden Hosted-Jev phrase '{item.get('found', '')}' "
            f"in {file_name}"
        )
    if label == "doc.drift.contradictory_cli_count":
        return (
            f"Reconcile contradictory or regressed CLI command count '{item.get('found', '')}' "
            f"in {file_name} (expected {expected}) — Run: {LIVING_DOCS_REMEDIATION_CMD}"
        )
    if label == "doc.drift.stale_sniper_max_files":
        return (
            f"Update stale sniper_max_files reference '{item.get('found', '')}' in {file_name} "
            f"to match {expected} from fractalpus.config.json — Run: {LIVING_DOCS_REMEDIATION_CMD}"
        )
    if label == "doc.drift.stale_model_default":
        return (
            f"Replace outdated pre-Rev-40 model default '{item.get('found', '')}' in {file_name} "
            f"with active Rev 40 QualityMaxx defaults from fractalpus.config.json"
        )
    if label.startswith("doc.drift."):
        return (
            f"Resolve living-doc drift '{item.get('found', '')}' in {file_name} — "
            f"Run: {LIVING_DOCS_REMEDIATION_CMD}"
        )
    if label == "living_doc.manifest_error":
        return f"Fix {LIVING_DOCS_MANIFEST_REL} and run: {LIVING_DOCS_REMEDIATION_CMD}"
    if label.startswith("living_doc."):
        return f"Sync living doc {file_name} — Run: {LIVING_DOCS_REMEDIATION_CMD}"
    if not expected:
        return f"Ensure {file_name} has a valid version matching the release target"
    if label == "project.version":
        return f'Update version = "{expected}" in pyproject.toml'
    if label == "json.version":
        return f'Update "version": "{expected}" in plugin.json'
    if label == "badge":
        return f'Update alt="Version: {expected}" in {file_name}'
    if label == "wheel_url":
        return f"Update release wheel URL to v{expected}/fractalpus-{expected}-py3-none-any.whl in {file_name}"
    if label == "wheel_url.tag":
        return f"Update wheel URL tag to v{expected} in {file_name}"
    if label == "wheel_url.filename":
        return f"Update wheel filename to fractalpus-{expected}-py3-none-any.whl in {file_name}"
    if label == "header":
        if file_name == "docs/AGENT-SETUP.md":
            return f"Update header version in docs/AGENT-SETUP.md to v{expected} (keep the v prefix)"
        return f"Update header version in {file_name} to {expected}"
    if label == "latest_release_heading":
        return f"Add or update latest release heading ## [{expected}] in CHANGELOG.md"
    return f"Update version in {file_name} to {expected}"


def _default_repo_root() -> Path:
    script_root = Path(__file__).resolve().parent.parent
    if (script_root / "pyproject.toml").is_file():
        return script_root
    return Path.cwd()


def _format_human(result: dict[str, Any], dry_run: bool) -> str:
    lines: list[str] = []
    mode = " [dry-run]" if dry_run else ""
    expected = result["expected_version"]
    lines.append(f"Release version parity check{mode}: expected={expected or '<none>'}")
    if result["matches"]:
        lines.append(f"Matches ({len(result['matches'])}):")
        for item in result["matches"]:
            lines.append(
                f"  OK   {item['file']}:{item['line']} [{item['label']}] = {item['found']}"
            )
    if result["mismatches"]:
        lines.append(f"Mismatches ({len(result['mismatches'])}):")
        for item in result["mismatches"]:
            lines.append(
                f"  FAIL {item['file']}:{item['line']} [{item['label']}] = {item['found']} (expected {item['expected']})"
            )
            hint = item.get("hint") or _remediation_hint(item)
            lines.append(f"    Fix: {hint}")
    if result.get("advisories"):
        lines.append(f"Advisories ({len(result['advisories'])}):")
        for item in result["advisories"]:
            code = item.get("code", ADVISORY_SYNC_PENDING)
            lines.append(
                f"  WARN [{code}] {item['file']}:{item['line']} [{item['label']}] = {item['found']} (live {item['expected']})"
            )
            hint = item.get("hint") or _remediation_hint(item)
            lines.append(f"    Sync later: {hint}")
    if result["missing_files"]:
        lines.append(f"Missing optional files ({len(result['missing_files'])}): {', '.join(result['missing_files'])}")
    lines.append(f"Status: {result['status']}")
    lines.append(f"Exit code: {result['exit_code']}")
    return "\n".join(lines)


def _format_markdown(result: dict[str, Any], dry_run: bool) -> str:
    mode = " [dry-run]" if dry_run else ""
    expected = result["expected_version"]
    summary = result["summary"]
    lines: list[str] = [
        f"### Release Version Parity Check{mode}",
        "",
        (
            f"**Status:** `{result['status']}` | "
            f"**Expected:** `{expected or '<none>'}` | "
            f"**Exit code:** `{result['exit_code']}` | "
            f"**Checked:** {summary['total_checked']} | "
            f"**Matches:** {summary['matches']} | "
            f"**Mismatches:** {summary['mismatches']} | "
            f"**Missing:** {summary['missing_files']}"
        ),
    ]
    if result["matches"] or result["mismatches"]:
        lines.extend(
            [
                "",
                "| Status | File | Line | Label | Found | Expected |",
                "| --- | --- | ---: | --- | --- | --- |",
            ]
        )
        for item in result["mismatches"]:
            lines.append(
                f"| FAIL | `{item['file']}` | {item['line']} | `{item['label']}` | `{item['found']}` | `{item['expected'] or '<none>'}` |"
            )
        for item in result["matches"]:
            lines.append(
                f"| OK | `{item['file']}` | {item['line']} | `{item['label']}` | `{item['found']}` | `{item['expected'] or '<none>'}` |"
            )
    else:
        lines.extend(["", "_No version references found._"])
    if result["mismatches"]:
        lines.extend(["", "#### Remediation"])
        for item in result["mismatches"]:
            hint = item.get("hint") or _remediation_hint(item)
            lines.append(f"- `{item['file']}:{item['line']}` — {hint}")
    if result.get("advisories"):
        lines.extend(["", f"#### Advisories (`{ADVISORY_SYNC_PENDING}`)"])
        for item in result["advisories"]:
            hint = item.get("hint") or _remediation_hint(item)
            lines.append(
                f"- `{item['file']}:{item['line']}` [`{item['label']}`] — {hint}"
            )
    if result["missing_files"]:
        missing = result["missing_files"]
        formatted_missing = ", ".join(f"`{name}`" for name in missing)
        lines.extend(["", f"Missing optional files ({len(missing)}): {formatted_missing}"])
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check release version parity across Fractalpus metadata and docs (read-only)."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root to inspect (default: parent of scripts/ or cwd).",
    )
    parser.add_argument(
        "--expected-version",
        default=None,
        help="Expected SemVer X.Y.Z override (default: pyproject.toml version or first found).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned checks and parity summary without modifying any files (script is always read-only).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--markdown",
        action="store_true",
        dest="markdown_output",
        help="Emit GitHub-Flavored Markdown summary table.",
    )
    parser.add_argument(
        "--step-summary",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="Append Markdown parity summary table to PATH (default: GITHUB_STEP_SUMMARY env var; clean no-op if unset/empty).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        default=None,
        help="Enforce 100%% exact living-docs autogen parity (also enabled via FRACTALPUS_STRICT_DOC_PARITY=1).",
    )
    parser.add_argument(
        "--strict-exit",
        action="store_true",
        default=False,
        help="Exit 2 with status 'warning' when no mismatches occur but optional release files are missing.",
    )
    return parser


def _append_step_summary(target: Path, markdown: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(markdown + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = (args.repo_root or _default_repo_root()).resolve()
    result = check_release_parity(
        repo_root,
        expected_version=args.expected_version,
        strict_exit=args.strict_exit,
        strict=args.strict,
    )

    if args.step_summary is not None:
        if args.step_summary == "":
            env_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
            summary_path = Path(env_path) if env_path else None
        else:
            summary_path = Path(args.step_summary)
        if summary_path is not None:
            _append_step_summary(summary_path, _format_markdown(result, dry_run=args.dry_run))

    if args.json_output:
        print(json.dumps(result, indent=2))
    elif args.markdown_output:
        print(_format_markdown(result, dry_run=args.dry_run))
    else:
        print(_format_human(result, dry_run=args.dry_run))

    return int(result["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
