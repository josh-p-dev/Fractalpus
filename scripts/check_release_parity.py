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
    rf"^##\s+\[(?P<heading>[^\]]+)\]",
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


def _check_readme_relative_links(
    repo_root: Path,
    text: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify that relative file links in README.md resolve to existing repo paths."""
    matches: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []
    in_fence = False
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        targets: list[str] = []
        for pattern in (_README_MD_LINK_RE, _README_HTML_ATTR_RE):
            for match in pattern.finditer(raw_line):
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
            resolved = (repo_root / rel_part).resolve()
            try:
                resolved.relative_to(repo_root.resolve())
                inside_repo = True
            except ValueError:
                inside_repo = False
            if inside_repo and resolved.exists():
                matches.append(
                    {
                        "file": "README.md",
                        "label": "readme.relative_link",
                        "line": line_no,
                        "found": raw_target,
                        "expected": rel_part,
                    }
                )
            else:
                entry: dict[str, Any] = {
                    "file": "README.md",
                    "label": "readme.broken_relative_link",
                    "line": line_no,
                    "found": raw_target,
                    "expected": "existing repo path",
                }
                entry["hint"] = _remediation_hint(entry)
                mismatches.append(entry)
    return matches, mismatches


def check_release_parity(
    repo_root: Path,
    expected_version: str | None = None,
    strict_exit: bool = False,
) -> dict[str, Any]:
    """Scan release files under *repo_root* and compare versions."""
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

    readme_path = repo_root / "README.md"
    if readme_path.is_file():
        rl_matches, rl_mismatches = _check_readme_relative_links(
            repo_root, readme_path.read_text(encoding="utf-8")
        )
        matches.extend(rl_matches)
        mismatches.extend(rl_mismatches)

    manifest_path = repo_root / LIVING_DOCS_MANIFEST_REL
    if manifest_path.is_file() or manifest_path.is_symlink():
        ld_matches, ld_mismatches = _check_living_docs_parity(repo_root, baseline)
        matches.extend(ld_matches)
        mismatches.extend(ld_mismatches)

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
        "expected_version": baseline,
        "summary": {
            "total_checked": len(matches) + len(mismatches),
            "matches": len(matches),
            "mismatches": len(mismatches),
            "missing_files": len(missing_files),
            "exit_code": exit_code,
        },
        "matches": matches,
        "mismatches": mismatches,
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
