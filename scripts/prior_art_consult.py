"""Deterministic, zero-network-required prior-art and graveyard auto-consult helper.

Scans local `.ops/graveyard.jsonl` scars (handling missing files and corrupt
JSONL lines gracefully) and optionally queries GitHub issues/PRs via `gh` CLI
(or an injected `gh_runner` callable for unit tests). Emits a compact,
deterministic JSON report to stdout.

Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
from typing import Any, Callable, Iterable

DEFAULT_GRAVEYARD_RELPATH = pathlib.Path(".ops") / "graveyard.jsonl"
DEFAULT_GH_LIMIT = 50
DEFAULT_MAX_MATCHES = 20
DEFAULT_GH_TIMEOUT_S = 30

GhRunner = Callable[..., tuple[int, str, str]]


def normalize_keywords(raw_keywords: Iterable[str] | None) -> list[str]:
    """Normalize comma-separated or repeated keywords into a sorted unique list."""
    if not raw_keywords:
        return []
    seen: set[str] = set()
    for item in raw_keywords:
        if not item:
            continue
        for part in str(item).split(","):
            token = part.strip().lower()
            if token:
                seen.add(token)
    return sorted(seen)


def _flatten_to_text(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (int, float, bool)):
        return [str(value)]
    if isinstance(value, dict):
        parts: list[str] = []
        for k in sorted(value.keys(), key=str):
            parts.append(str(k))
            parts.extend(_flatten_to_text(value[k]))
        return parts
    if isinstance(value, (list, tuple, set)):
        parts = []
        for elem in value:
            parts.extend(_flatten_to_text(elem))
        return parts
    return [str(value)]


def _match_keywords(text: str, keywords: list[str]) -> list[str]:
    haystack = text.lower()
    return [kw for kw in keywords if kw in haystack]


def _compact_graveyard_entry(
    record: dict[str, Any],
    *,
    line_no: int,
    matched_keywords: list[str],
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "line": line_no,
        "matched_keywords": matched_keywords,
    }
    for key in (
        "id",
        "signature",
        "hypothesis",
        "hypothesis_tested",
        "falsified_by",
        "do_instead",
        "trust_tier",
        "files_touched",
        "tags",
    ):
        val = record.get(key)
        if val not in (None, "", [], {}):
            entry[key] = val
    return entry


def search_graveyard(
    graveyard_path: pathlib.Path,
    keywords: list[str],
    *,
    max_matches: int = DEFAULT_MAX_MATCHES,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Search a JSONL graveyard file for case-insensitive keyword matches."""
    warnings: list[str] = []
    if not keywords or not graveyard_path.exists():
        return [], warnings

    matches: list[dict[str, Any]] = []
    try:
        raw_text = graveyard_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        warnings.append(f"Failed to read graveyard file {graveyard_path}: {exc}")
        return [], warnings

    for line_no, line in enumerate(raw_text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            warnings.append(
                f"Skipping corrupt JSONL line {line_no} in {graveyard_path}: {exc.msg}"
            )
            continue
        if not isinstance(parsed, dict):
            warnings.append(
                f"Skipping non-object JSONL line {line_no} in {graveyard_path}"
            )
            continue

        searchable = " ".join(_flatten_to_text(parsed))
        matched = _match_keywords(searchable, keywords)
        if matched:
            matches.append(
                _compact_graveyard_entry(
                    parsed, line_no=line_no, matched_keywords=matched
                )
            )

    matches.sort(key=lambda item: (-len(item["matched_keywords"]), item["line"]))
    if max_matches > 0:
        matches = matches[:max_matches]
    return matches, warnings


def _default_gh_runner(
    args: list[str],
    *,
    timeout: int = DEFAULT_GH_TIMEOUT_S,
    cwd: pathlib.Path | None = None,
) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(cwd) if cwd is not None else None,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _gh_label_names(labels: Any) -> list[str]:
    if not isinstance(labels, list):
        return []
    names: list[str] = []
    for item in labels:
        if isinstance(item, dict) and item.get("name"):
            names.append(str(item["name"]))
        elif isinstance(item, str) and item.strip():
            names.append(item.strip())
    return sorted(names)


def search_github(
    kind: str,
    keywords: list[str],
    *,
    repo_root: pathlib.Path | None = None,
    limit: int = DEFAULT_GH_LIMIT,
    max_matches: int = DEFAULT_MAX_MATCHES,
    gh_runner: GhRunner | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Query GitHub issues or PRs via `gh` CLI (or injected `gh_runner`)."""
    warnings: list[str] = []
    if not keywords:
        return [], warnings

    if kind == "issues":
        args = [
            "issue",
            "list",
            "--state",
            "all",
            "--json",
            "number,title,state,labels,url",
            "--limit",
            str(limit),
        ]
    elif kind == "prs":
        args = [
            "pr",
            "list",
            "--state",
            "all",
            "--json",
            "number,title,state,url",
            "--limit",
            str(limit),
        ]
    else:
        raise ValueError(f"Unsupported GitHub search kind: {kind!r}")

    runner = gh_runner if gh_runner is not None else _default_gh_runner
    try:
        returncode, stdout, stderr = runner(
            args, timeout=DEFAULT_GH_TIMEOUT_S, cwd=repo_root
        )
    except FileNotFoundError:
        warnings.append(f"gh CLI not found while querying {kind}")
        return [], warnings
    except subprocess.TimeoutExpired:
        warnings.append(f"gh {kind} query timed out after {DEFAULT_GH_TIMEOUT_S}s")
        return [], warnings
    except Exception as exc:  # noqa: BLE001 - degrade gracefully with warning
        warnings.append(f"gh {kind} query failed: {exc}")
        return [], warnings

    if returncode != 0:
        detail = (stderr or stdout or "").strip().splitlines()
        snippet = detail[0][:200] if detail else f"exit code {returncode}"
        warnings.append(f"gh {kind} query returned {returncode}: {snippet}")
        return [], warnings

    try:
        items = json.loads(stdout or "[]")
    except json.JSONDecodeError as exc:
        warnings.append(f"Invalid JSON from gh {kind} query: {exc.msg}")
        return [], warnings

    if not isinstance(items, list):
        warnings.append(f"Unexpected non-list JSON from gh {kind} query")
        return [], warnings

    matches: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        labels = _gh_label_names(item.get("labels")) if kind == "issues" else []
        searchable = " ".join(
            _flatten_to_text(
                [
                    item.get("number"),
                    item.get("title"),
                    item.get("state"),
                    item.get("url"),
                    labels,
                ]
            )
        )
        matched = _match_keywords(searchable, keywords)
        if not matched:
            continue
        entry: dict[str, Any] = {
            "number": int(item.get("number", 0)),
            "title": str(item.get("title", "")),
            "state": str(item.get("state", "")),
            "url": str(item.get("url", "")),
            "matched_keywords": matched,
        }
        if kind == "issues" and labels:
            entry["labels"] = labels
        matches.append(entry)

    matches.sort(key=lambda entry: (-len(entry["matched_keywords"]), entry["number"]))
    if max_matches > 0:
        matches = matches[:max_matches]
    return matches, warnings


def consult_prior_art(
    keywords: Iterable[str],
    *,
    repo_root: str | pathlib.Path = ".",
    graveyard_path: str | pathlib.Path | None = None,
    include_gh: bool = False,
    limit: int = DEFAULT_GH_LIMIT,
    max_matches: int = DEFAULT_MAX_MATCHES,
    gh_runner: GhRunner | None = None,
) -> dict[str, Any]:
    """Run local graveyard scan and optional GitHub issue/PR search."""
    norm_keywords = normalize_keywords(keywords)
    root_path = pathlib.Path(repo_root)
    gy_path = (
        pathlib.Path(graveyard_path)
        if graveyard_path is not None
        else root_path / DEFAULT_GRAVEYARD_RELPATH
    )

    warnings: list[str] = []
    graveyard_matches, gy_warnings = search_graveyard(
        gy_path, norm_keywords, max_matches=max_matches
    )
    warnings.extend(gy_warnings)

    issue_matches: list[dict[str, Any]] = []
    pr_matches: list[dict[str, Any]] = []
    if include_gh or gh_runner is not None:
        issue_matches, issue_warnings = search_github(
            "issues",
            norm_keywords,
            repo_root=root_path,
            limit=limit,
            max_matches=max_matches,
            gh_runner=gh_runner,
        )
        warnings.extend(issue_warnings)
        pr_matches, pr_warnings = search_github(
            "prs",
            norm_keywords,
            repo_root=root_path,
            limit=limit,
            max_matches=max_matches,
            gh_runner=gh_runner,
        )
        warnings.extend(pr_warnings)

    return {
        "keywords": norm_keywords,
        "matches": {
            "graveyard": graveyard_matches,
            "issues": issue_matches,
            "prs": pr_matches,
        },
        "warnings": warnings,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Consult local .ops/graveyard.jsonl scars and optional GitHub "
            "issues/PRs for prior art."
        )
    )
    parser.add_argument(
        "--keywords",
        action="append",
        default=[],
        help="Keyword(s) to search for (comma-separated or repeatable).",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory (default: current directory).",
    )
    parser.add_argument(
        "--graveyard-path",
        default=None,
        help="Override path to graveyard.jsonl (default: <repo-root>/.ops/graveyard.jsonl).",
    )
    parser.add_argument(
        "--include-gh",
        action="store_true",
        help="Also query GitHub issues and PRs using the `gh` CLI.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_GH_LIMIT,
        help=f"Maximum items fetched per GitHub list call (default: {DEFAULT_GH_LIMIT}).",
    )
    parser.add_argument(
        "--max-matches",
        type=int,
        default=DEFAULT_MAX_MATCHES,
        help=f"Maximum matches returned per source (default: {DEFAULT_MAX_MATCHES}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=True,
        help="Emit JSON output to stdout (default: enabled).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = consult_prior_art(
        args.keywords,
        repo_root=args.repo_root,
        graveyard_path=args.graveyard_path,
        include_gh=args.include_gh,
        limit=args.limit,
        max_matches=args.max_matches,
    )
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
