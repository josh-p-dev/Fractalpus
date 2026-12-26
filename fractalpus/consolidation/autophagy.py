"""Layer 4 Sleep Autophagy: autonomic anti-fossilization immune reflex.

Provides language-agnostic, zero-config detectors for:
1. Cement tests (tests churned frequently during unrelated refactors).
2. SSOT literal drift (duplicated URLs, pricing rates, model slugs, semvers,
   and filename/module tuples across multiple source files).
3. Graveyard antibody emission (v2.0 HarvestedScar-compatible JSONL records).
4. Fail-closed entropy-reaper PR planning gated by immutable safety rails.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlparse

from fractalpus.rsi.immutable_rails import (
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_path_immutable,
)

__all__ = [
    "DEFAULT_AUTOPHAGY_TTL_DAYS",
    "DEFAULT_AUTOPHAGY_TTL_WAVES",
    "DEFAULT_REPORT_RELPATH",
    "SCHEMA_VERSION",
    "build_entropy_reaper_pr_plan",
    "detect_cement_tests",
    "detect_stagnant_overlays_and_organs",
    "emit_graveyard_antibodies",
    "main",
    "run_autophagy_sweep",
    "scan_ssot_literal_drift",
]

SCHEMA_VERSION = "1.0"
DEFAULT_AUTOPHAGY_TTL_DAYS = 14
DEFAULT_AUTOPHAGY_TTL_WAVES = 3
DEFAULT_REPORT_RELPATH = Path(".ops/consolidation/autophagy_report.json")

_COMMIT_SENTINEL = "__AUTOPHAGY_COMMIT__"
_GIT_TIMEOUT_SECONDS = 60
_OVERSIZED_FILE_BYTES = 512 * 1024

_PRUNED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        "target",
        "dist",
        "build",
        "__pycache__",
        ".venv",
        "venv",
        ".ops",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".codex",
        "vendor",
        "coverage",
    }
)

_SOURCE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".go",
        ".rs",
        ".java",
        ".cs",
        ".rb",
        ".sh",
        ".yml",
        ".yaml",
        ".toml",
    }
)

_TEST_DIR_SEGMENTS: frozenset[str] = frozenset(
    {"test", "tests", "__tests__", "spec", "specs"}
)

_TEST_FILENAME_RE = re.compile(
    r"^(?:test_.*|.*_test|.*\.test|.*\.spec|.*Test|.*Tests|.*Spec|.*_spec)\.[A-Za-z0-9]+$"
)

_BUGFIX_SUBJECT_RE = re.compile(
    r"\b(?:fix(?:e[ds]|ing)?|bugs?|regress(?:ed|ion|ions)?|revert(?:ed|s|ing)?|"
    r"hotfix(?:es)?|patch(?:ed|es|ing)?|crash(?:ed|es|ing)?|broken|cve(?:-\d{4}-\d+)?|"
    r"security)\b",
    re.IGNORECASE,
)

_SSOT_OWNER_HINTS: frozenset[str] = frozenset(
    {
        "config",
        "constants",
        "ssot",
        "settings",
        "defaults",
        "schema",
        "version",
        "ledger",
        "pricing",
        "budget",
    }
)

_URL_RE = re.compile(r"https?://[^\s'\"<>\]\)`]+", re.IGNORECASE)
_PLACEHOLDER_HOSTS: frozenset[str] = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "localhost",
        "127.0.0.1",
        "0.0.0.0",
        "w3.org",
        "schemas.openxmlformats.org",
        "schemas.xmlsoap.org",
    }
)

_PRICING_STR_RE = re.compile(
    r"\$\s*\d+(?:\.\d+)?\s*/\s*(?:1[MmKk]|[MmKk]|1000|1000000|million|tok(?:en)?s?)",
    re.IGNORECASE,
)
_PRICING_ASSIGN_RE = re.compile(
    r"""(?ix)
    \b([A-Za-z_][A-Za-z0-9_]*(?:price|usd|per_1m|per_1k|token_cost|cost_usd|rate_usd|billing_rate|rate_card|tariff)[A-Za-z0-9_]*)\b
    \s*[:=]\s*
    (\d+(?:\.\d+)?)
    """
)
_MODEL_SLUG_RE = re.compile(
    r"\b(?:"
    r"gemini-[a-z0-9][a-z0-9.-]*|"
    r"gpt-[0-9][a-z0-9.-]*|"
    r"jev-[0-9][a-z0-9.-]*|"
    r"claude-[a-z0-9][a-z0-9.-]*|"
    r"llama-[a-z0-9][a-z0-9.-]*|"
    r"mistral-[a-z0-9][a-z0-9.-]*|"
    r"o[134]-[a-z0-9][a-z0-9.-]*"
    r")\b",
    re.IGNORECASE,
)
_NON_MODEL_SLUGS: frozenset[str] = frozenset(
    {
        "claude-plugin",
        "claude-code",
        "claude-cli",
        "claude-desktop",
        "claude-hooks",
    }
)
_SEMVER_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])"
    r"(v?\d+\.\d+\.\d+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+[0-9A-Za-z.-]+)?)"
    r"(?![A-Za-z0-9_./:-])"
)
_PLACEHOLDER_SEMVERS: frozenset[str] = frozenset({"0.0.0", "1.0.0", "1.2.3", "0.1.0"})

_FILENAME_LIKE_RE = re.compile(r"^[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8}$")
_MODULE_LIKE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+$")
_PRICE_NAME_RE = re.compile(
    r"(?:price|usd|per_1m|per_1k|token_cost|cost_usd|rate_usd|billing_rate|rate_card|tariff)",
    re.IGNORECASE,
)
_COMMIT_TITLE = "refactor(autophagy): reap fossilized literals & cement tests"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_relpath(path: str | Path) -> str:
    raw = str(path).replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    return raw


def _is_test_path(rel_path: str) -> bool:
    posix = PurePosixPath(_normalize_relpath(rel_path))
    parts_lower = {p.lower() for p in posix.parts[:-1]}
    if parts_lower & _TEST_DIR_SEGMENTS:
        return True
    return bool(_TEST_FILENAME_RE.match(posix.name))


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_canonical_json(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _replace_with_retry(src: Path, dst: Path, *, attempts: int = 5) -> None:
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(0.02 * (attempt + 1))


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(normalized)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _truncate(text: str, limit: int = 200) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _clean_url(raw: str) -> str | None:
    url = raw.rstrip(".,;:)'>\"]}`")
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return None
    if not host:
        return None
    if host in _PLACEHOLDER_HOSTS or host.startswith("schemas."):
        return None
    if parsed.path in ("", "/") and not parsed.query:
        return None
    return url


def _clean_model_slug(raw: str) -> str:
    slug = raw.lower().rstrip(".-")
    if slug in _NON_MODEL_SLUGS:
        return ""
    return slug


def _clean_semver(raw: str) -> str | None:
    ver = raw.strip()
    core = ver.lstrip("vV").split("-", 1)[0].split("+", 1)[0]
    if core in _PLACEHOLDER_SEMVERS:
        return None
    return ver


_TRIVIAL_PRICING_STRS: frozenset[str] = frozenset(
    {"0", "0.0", "1", "1.0", "-1", "-1.0"}
)


def _is_trivial_pricing_rate(value: int | float | str) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return abs(float(value)) in (0.0, 1.0)
    normalized = value.strip()
    if normalized in _TRIVIAL_PRICING_STRS:
        return True
    try:
        return abs(float(normalized)) in (0.0, 1.0)
    except ValueError:
        return False


def _is_filename_or_module_literal(value: str) -> bool:
    if not value or any(ch.isspace() for ch in value):
        return False
    if len(value) > 120:
        return False
    if "://" in value:
        return False
    if _FILENAME_LIKE_RE.match(value):
        return True
    if _MODULE_LIKE_RE.match(value):
        return True
    return False


def _ssot_owner_rank(rel_path: str, file_occurrences: int) -> tuple[int, int, int, str]:
    posix = PurePosixPath(rel_path)
    tokens = {posix.stem.lower()}
    for part in posix.parts[:-1]:
        tokens.add(part.lower())
    has_hint = any(hint in token for token in tokens for hint in _SSOT_OWNER_HINTS)
    return (0 if has_hint else 1, len(posix.parts), -file_occurrences, rel_path)


def _suggested_symbol(kind: str, value: str) -> str:
    raw = f"{kind}_{value}".upper()
    slug = re.sub(r"[^A-Z0-9]+", "_", raw).strip("_")
    slug = re.sub(r"_+", "_", slug)
    if not slug or slug[0].isdigit():
        slug = f"SSOT_{slug}" if slug else "SSOT_VALUE"
    if len(slug) > 64:
        slug = slug[:64].rstrip("_")
    return slug


def _parse_git_numstat(output: str) -> list[tuple[str, str, list[tuple[str, int]]]]:
    commits: list[tuple[str, str, list[tuple[str, int]]]] = []
    cur_sha: str | None = None
    cur_subject = ""
    cur_files: list[tuple[str, int]] = []

    for line in output.splitlines():
        if line.startswith(_COMMIT_SENTINEL):
            if cur_sha is not None:
                commits.append((cur_sha, cur_subject, cur_files))
            payload = line[len(_COMMIT_SENTINEL) :]
            if "\x1f" in payload:
                cur_sha, cur_subject = payload.split("\x1f", 1)
            else:
                cur_sha, cur_subject = payload, ""
            cur_files = []
            continue
        if cur_sha is None or not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added_s, deleted_s, path_s = parts
        added = 0 if added_s == "-" else (int(added_s) if added_s.isdigit() else 0)
        deleted = 0 if deleted_s == "-" else (int(deleted_s) if deleted_s.isdigit() else 0)
        cur_files.append((_normalize_relpath(path_s), added + deleted))

    if cur_sha is not None:
        commits.append((cur_sha, cur_subject, cur_files))
    return commits


def detect_cement_tests(
    repo_root: Path | str,
    *,
    max_commits: int = 120,
    churn_threshold: float = 0.5,
    min_commits: int = 3,
    min_unrelated_commits: int = 2,
    include_deleted: bool = False,
) -> dict[str, Any]:
    """Detect test files frequently churned alongside unrelated refactors."""
    root = Path(repo_root)
    warnings: list[str] = []
    cmd = [
        "git",
        "log",
        "--no-renames",
        "--numstat",
        f"--format={_COMMIT_SENTINEL}%H%x1f%s",
        "-n",
        str(int(max_commits)),
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        warnings.append("git executable not found on PATH")
        return {
            "commits_scanned": 0,
            "test_files_seen": 0,
            "deleted_test_files_skipped": 0,
            "flagged_count": 0,
            "cement_tests": [],
            "all_test_metrics": [],
            "git_available": False,
            "warnings": warnings,
        }
    except subprocess.TimeoutExpired:
        warnings.append(f"git log timed out after {_GIT_TIMEOUT_SECONDS}s")
        return {
            "commits_scanned": 0,
            "test_files_seen": 0,
            "deleted_test_files_skipped": 0,
            "flagged_count": 0,
            "cement_tests": [],
            "all_test_metrics": [],
            "git_available": False,
            "warnings": warnings,
        }
    except OSError as exc:
        warnings.append(f"git invocation failed: {exc}")
        return {
            "commits_scanned": 0,
            "test_files_seen": 0,
            "deleted_test_files_skipped": 0,
            "flagged_count": 0,
            "cement_tests": [],
            "all_test_metrics": [],
            "git_available": False,
            "warnings": warnings,
        }

    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        warnings.append(stderr or f"git log exited with status {proc.returncode}")
        return {
            "commits_scanned": 0,
            "test_files_seen": 0,
            "deleted_test_files_skipped": 0,
            "flagged_count": 0,
            "cement_tests": [],
            "all_test_metrics": [],
            "git_available": False,
            "warnings": warnings,
        }

    commits = _parse_git_numstat(proc.stdout or "")
    stats: dict[str, dict[str, Any]] = {}

    for _sha, subject, files in commits:
        if not files:
            continue
        is_bugfix = bool(_BUGFIX_SUBJECT_RE.search(subject))
        test_files = [(p, c) for p, c in files if _is_test_path(p)]
        if not test_files:
            continue
        non_test_paths = [p for p, _ in files if not _is_test_path(p)]

        for test_path, churn in test_files:
            entry = stats.setdefault(
                test_path,
                {
                    "commits_touched": 0,
                    "unrelated_refactor_commits": 0,
                    "bugfix_commits": 0,
                    "lines_churned": 0,
                    "cochanged": set(),
                },
            )
            entry["commits_touched"] += 1
            entry["lines_churned"] += churn
            if is_bugfix:
                entry["bugfix_commits"] += 1
            elif non_test_paths:
                entry["unrelated_refactor_commits"] += 1
                entry["cochanged"].update(non_test_paths)

    all_metrics: list[dict[str, Any]] = []
    cement_tests: list[dict[str, Any]] = []
    deleted_test_files_skipped = 0
    for test_path, entry in stats.items():
        if not include_deleted and not (root / test_path).is_file():
            deleted_test_files_skipped += 1
            continue
        touched = int(entry["commits_touched"])
        unrelated = int(entry["unrelated_refactor_commits"])
        bugfix = int(entry["bugfix_commits"])
        churn_ratio = round(unrelated / touched, 4) if touched > 0 else 0.0
        severity = "P1" if (churn_ratio >= 0.75 and touched >= 4) else "P2"
        flagged = (
            touched >= min_commits
            and unrelated >= min_unrelated_commits
            and churn_ratio >= churn_threshold
        )
        reason = (
            f"touched in {unrelated}/{touched} unrelated refactor commits "
            f"(ratio={churn_ratio:.2f}, bugfix_commits={bugfix})"
        )
        record = {
            "path": test_path,
            "commits_touched": touched,
            "unrelated_refactor_commits": unrelated,
            "bugfix_commits": bugfix,
            "churn_ratio": churn_ratio,
            "lines_churned": int(entry["lines_churned"]),
            "cochanged_source_files": sorted(entry["cochanged"]),
            "severity": severity,
            "reason": reason,
            "flagged": flagged,
        }
        all_metrics.append(record)
        if flagged:
            cement_tests.append(record)

    sort_key = lambda item: (-item["churn_ratio"], -item["commits_touched"], item["path"])
    all_metrics.sort(key=sort_key)
    cement_tests.sort(key=sort_key)

    return {
        "commits_scanned": len(commits),
        "test_files_seen": len(all_metrics),
        "deleted_test_files_skipped": deleted_test_files_skipped,
        "flagged_count": len(cement_tests),
        "cement_tests": cement_tests,
        "all_test_metrics": all_metrics,
        "git_available": True,
        "warnings": warnings,
    }


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _scan_text_for_literals(
    text: str,
    *,
    line_offset: int,
    col_offset: int,
    rel_path: str,
    source_lines: list[str],
    buckets: dict[tuple[str, str], list[dict[str, Any]]],
    include_pricing_assign: bool = False,
) -> None:
    if len(text) < 5:
        return

    has_url = "://" in text
    has_dollar = "$" in text
    has_hyphen = "-" in text
    has_dot = "." in text
    has_assign = include_pricing_assign and ("=" in text or ":" in text)
    if not (has_url or has_dollar or has_hyphen or has_dot or has_assign):
        return

    line_no = line_offset
    snippet: str | None = None

    def _get_snippet() -> str:
        nonlocal snippet
        if snippet is None:
            raw = (
                source_lines[line_no - 1].strip()
                if 1 <= line_no <= len(source_lines)
                else text.strip()
            )
            snippet = _truncate(raw, 160)
        return snippet

    url_spans: list[tuple[int, int]] = []
    if has_url:
        for match in _URL_RE.finditer(text):
            cleaned = _clean_url(match.group(0))
            if cleaned:
                url_spans.append((match.start(), match.end()))
                buckets[("url", cleaned)].append(
                    {
                        "path": rel_path,
                        "line": line_no,
                        "col": col_offset + match.start(),
                        "snippet": _get_snippet(),
                    }
                )

    def _inside_url(pos: int) -> bool:
        return any(start <= pos < end for start, end in url_spans)

    if has_dollar:
        for match in _PRICING_STR_RE.finditer(text):
            val = re.sub(r"\s+", "", match.group(0))
            buckets[("pricing_rate", val)].append(
                {
                    "path": rel_path,
                    "line": line_no,
                    "col": col_offset + match.start(),
                    "snippet": _get_snippet(),
                }
            )

    if has_assign:
        for match in _PRICING_ASSIGN_RE.finditer(text):
            val = match.group(2)
            if _is_trivial_pricing_rate(val):
                continue
            buckets[("pricing_rate", val)].append(
                {
                    "path": rel_path,
                    "line": line_no,
                    "col": col_offset + match.start(2),
                    "snippet": _get_snippet(),
                }
            )

    if has_hyphen:
        for match in _MODEL_SLUG_RE.finditer(text):
            if _inside_url(match.start()):
                continue
            val = _clean_model_slug(match.group(0))
            if val:
                buckets[("model_slug", val)].append(
                    {
                        "path": rel_path,
                        "line": line_no,
                        "col": col_offset + match.start(),
                        "snippet": _get_snippet(),
                    }
                )

    if has_dot:
        for match in _SEMVER_RE.finditer(text):
            if _inside_url(match.start()):
                continue
            val = _clean_semver(match.group(1))
            if val:
                buckets[("semver", val)].append(
                    {
                        "path": rel_path,
                        "line": line_no,
                        "col": col_offset + match.start(1),
                        "snippet": _get_snippet(),
                    }
                )


def _extract_python_literals(
    rel_path: str,
    content: str,
    buckets: dict[tuple[str, str], list[dict[str, Any]]],
    warnings: list[str],
) -> None:
    try:
        tree = ast.parse(content, filename=rel_path)
    except SyntaxError as exc:
        warnings.append(f"syntax error in {rel_path}: {exc.msg}")
        return

    source_lines = content.splitlines()
    doc_ids = _docstring_node_ids(tree)

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in doc_ids:
                continue
            _scan_text_for_literals(
                node.value,
                line_offset=getattr(node, "lineno", 1),
                col_offset=getattr(node, "col_offset", 0),
                rel_path=rel_path,
                source_lines=source_lines,
                buckets=buckets,
                include_pricing_assign=False,
            )

        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            values: list[str] = []
            all_str = True
            for elt in node.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    values.append(elt.value)
                else:
                    all_str = False
                    break
            if all_str:
                distinct = sorted(set(values))
                if len(distinct) >= 3 and all(_is_filename_or_module_literal(v) for v in distinct):
                    key = ",".join(distinct)
                    lineno = getattr(node, "lineno", 1)
                    snippet = (
                        source_lines[lineno - 1].strip()
                        if 1 <= lineno <= len(source_lines)
                        else key
                    )
                    buckets[("filename_tuple", key)].append(
                        {
                            "path": rel_path,
                            "line": lineno,
                            "col": getattr(node, "col_offset", 0),
                            "snippet": _truncate(snippet, 160),
                        }
                    )

        if isinstance(node, ast.Assign):
            if (
                isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, (int, float))
                and not isinstance(node.value.value, bool)
            ):
                if (
                    not _is_trivial_pricing_rate(node.value.value)
                    and any(
                        isinstance(t, ast.Name) and _PRICE_NAME_RE.search(t.id)
                        for t in node.targets
                    )
                ):
                    lineno = getattr(node.value, "lineno", 1)
                    snippet = (
                        source_lines[lineno - 1].strip()
                        if 1 <= lineno <= len(source_lines)
                        else str(node.value.value)
                    )
                    buckets[("pricing_rate", str(node.value.value))].append(
                        {
                            "path": rel_path,
                            "line": lineno,
                            "col": getattr(node.value, "col_offset", 0),
                            "snippet": _truncate(snippet, 160),
                        }
                    )

        elif isinstance(node, ast.AnnAssign):
            if (
                node.value is not None
                and isinstance(node.target, ast.Name)
                and _PRICE_NAME_RE.search(node.target.id)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, (int, float))
                and not isinstance(node.value.value, bool)
                and not _is_trivial_pricing_rate(node.value.value)
            ):
                lineno = getattr(node.value, "lineno", 1)
                snippet = (
                    source_lines[lineno - 1].strip()
                    if 1 <= lineno <= len(source_lines)
                    else str(node.value.value)
                )
                buckets[("pricing_rate", str(node.value.value))].append(
                    {
                        "path": rel_path,
                        "line": lineno,
                        "col": getattr(node.value, "col_offset", 0),
                        "snippet": _truncate(snippet, 160),
                    }
                )

        elif isinstance(node, ast.Dict):
            for k_node, v_node in zip(node.keys, node.values):
                if (
                    isinstance(k_node, ast.Constant)
                    and isinstance(k_node.value, str)
                    and _PRICE_NAME_RE.search(k_node.value)
                    and isinstance(v_node, ast.Constant)
                    and isinstance(v_node.value, (int, float))
                    and not isinstance(v_node.value, bool)
                    and not _is_trivial_pricing_rate(v_node.value)
                ):
                    lineno = getattr(v_node, "lineno", 1)
                    snippet = (
                        source_lines[lineno - 1].strip()
                        if 1 <= lineno <= len(source_lines)
                        else str(v_node.value)
                    )
                    buckets[("pricing_rate", str(v_node.value))].append(
                        {
                            "path": rel_path,
                            "line": lineno,
                            "col": getattr(v_node, "col_offset", 0),
                            "snippet": _truncate(snippet, 160),
                        }
                    )


def _strip_comments_for_scan(content: str) -> list[str]:
    """Return lines with block and line comments blanked out."""
    lines: list[str] = []
    in_block = False
    for raw_line in content.splitlines():
        line = raw_line
        if in_block:
            end_idx = line.find("*/")
            if end_idx == -1:
                lines.append("")
                continue
            line = line[end_idx + 2 :]
            in_block = False
        while "/*" in line:
            start_idx = line.find("/*")
            end_idx = line.find("*/", start_idx + 2)
            if end_idx == -1:
                line = line[:start_idx]
                in_block = True
                break
            line = line[:start_idx] + line[end_idx + 2 :]
        stripped = line.lstrip()
        if stripped.startswith("#") or stripped.startswith("//"):
            lines.append("")
            continue
        lines.append(line)
    return lines


def _extract_non_python_literals(
    rel_path: str,
    content: str,
    buckets: dict[tuple[str, str], list[dict[str, Any]]],
) -> None:
    cleaned_lines = _strip_comments_for_scan(content)
    for idx, line in enumerate(cleaned_lines, start=1):
        if not line.strip():
            continue
        _scan_text_for_literals(
            line,
            line_offset=idx,
            col_offset=0,
            rel_path=rel_path,
            source_lines=cleaned_lines,
            buckets=buckets,
            include_pricing_assign=True,
        )


def scan_ssot_literal_drift(
    repo_root: Path | str,
    *,
    min_files: int = 2,
    max_files: int = 5000,
    include_tests: bool = False,
) -> dict[str, Any]:
    """Scan polyglot source files for duplicated literals drifting from an SSOT."""
    root = Path(repo_root)
    warnings: list[str] = []
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    files_scanned = 0

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _PRUNED_DIRS)
        for fname in sorted(filenames):
            if files_scanned >= max_files:
                warnings.append(f"stopped after scanning {max_files} files")
                break
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() not in _SOURCE_EXTENSIONS:
                continue
            try:
                rel_path = _normalize_relpath(fpath.relative_to(root))
            except ValueError:
                continue
            if not include_tests and _is_test_path(rel_path):
                continue
            try:
                size = fpath.stat().st_size
            except OSError as exc:
                warnings.append(f"could not stat {rel_path}: {exc}")
                continue
            if size > _OVERSIZED_FILE_BYTES:
                warnings.append(f"skipped oversized file {rel_path} ({size} bytes)")
                continue
            try:
                content = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                warnings.append(f"could not read {rel_path}: {exc}")
                continue

            files_scanned += 1
            if fpath.suffix.lower() == ".py":
                _extract_python_literals(rel_path, content, buckets, warnings)
            else:
                _extract_non_python_literals(rel_path, content, buckets)
        if files_scanned >= max_files:
            break

    literal_drifts: list[dict[str, Any]] = []
    for (kind, value), occs in buckets.items():
        counts = Counter(o["path"] for o in occs)
        if len(counts) < min_files:
            continue
        owner = min(counts.keys(), key=lambda p: _ssot_owner_rank(p, counts[p]))
        symbol = _suggested_symbol(kind, value)
        sorted_occs = sorted(occs, key=lambda o: (o["path"], o["line"], o["col"]))
        refactor_candidates = [
            {
                "path": o["path"],
                "line": o["line"],
                "col": o["col"],
                "snippet": o["snippet"],
                "replace_with_import": f"from {owner} import {symbol}",
                "reason": f"duplicate {kind} literal; canonical SSOT owner is {owner}",
            }
            for o in sorted_occs
            if o["path"] != owner
        ]
        literal_drifts.append(
            {
                "kind": kind,
                "value": value,
                "file_count": len(counts),
                "ssot_owner": owner,
                "suggested_symbol": symbol,
                "occurrences": sorted_occs,
                "refactor_candidates": refactor_candidates,
            }
        )

    literal_drifts.sort(key=lambda d: (-d["file_count"], d["kind"], d["value"]))

    return {
        "files_scanned": files_scanned,
        "drift_count": len(literal_drifts),
        "literal_drifts": literal_drifts,
        "warnings": warnings,
    }


def _extract_finding_lists(
    findings: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    raw_cement = findings.get("cement_tests")
    if isinstance(raw_cement, Mapping):
        cement_list = list(raw_cement.get("cement_tests") or [])
    elif isinstance(raw_cement, list):
        cement_list = list(raw_cement)
    else:
        cement_list = []

    raw_drift = findings.get("ssot_drift")
    if isinstance(raw_drift, Mapping):
        drift_list = list(raw_drift.get("literal_drifts") or [])
    elif isinstance(findings.get("literal_drifts"), list):
        drift_list = list(findings.get("literal_drifts") or [])
    else:
        drift_list = []

    return cement_list, drift_list


def _compute_entropy_score(
    cement_list: Sequence[Mapping[str, Any]],
    drift_list: Sequence[Mapping[str, Any]],
) -> float:
    score = len(cement_list) * 1.0
    for item in drift_list:
        if item.get("kind") == "filename_tuple":
            score += 0.5
        else:
            file_count = int(item.get("file_count", 2))
            score += 0.25 * max(1, file_count - 1)
    return round(score, 4)


def _build_scar_record(
    *,
    kind: str,
    fingerprint: str,
    severity: str,
    title: str,
    symptom: str,
    symptom_pattern: str,
    advice: str,
    do_instead: str,
    file_line: str,
    globs: list[str],
    tags: list[str],
    ttl_days: int,
    ttl_waves: int,
    now_dt: datetime,
) -> dict[str, Any]:
    scar_id = f"scar-autophagy-{fingerprint[:12]}"
    created_utc = _format_utc(now_dt)
    expires_utc = _format_utc(now_dt + timedelta(days=int(ttl_days)))
    receipt_hash = hashlib.sha256(
        f"{scar_id}|{fingerprint}|{file_line}|{title}".encode("utf-8")
    ).hexdigest()
    return {
        "schema_version": "2.0",
        "event": "scar_recorded",
        "id": scar_id,
        "scar_id": scar_id,
        "fingerprint": fingerprint,
        "created_utc": created_utc,
        "valid_from": created_utc,
        "expires_utc": expires_utc,
        "valid_to": expires_utc,
        "ttl_days": int(ttl_days),
        "ttl_waves": int(ttl_waves),
        "invalid_at": None,
        "superseded_by": None,
        "trust_tier": "receipt_verified",
        "state": "active",
        "status": "active",
        "antibody_state": "active",
        "active": True,
        "severity": severity,
        "source": "sleep_autophagy",
        "title": title,
        "symptom": symptom,
        "symptom_pattern": symptom_pattern,
        "antibody_advice": _truncate(advice, 200),
        "do_instead": _truncate(do_instead, 200),
        "falsifying_receipt_sha256": receipt_hash,
        "falsifying_receipt": receipt_hash,
        "file_line": file_line,
        "command": "python -m fractalpus.consolidation.autophagy",
        "exit_code": 0,
        "globs": globs,
        "owned_globs": globs,
        "tags": tags,
        "tools": [],
        "trigger_matcher": f"{kind}:{symptom_pattern}",
        "hit_count": 1,
        "prevented_count": 0,
        "override_count": 0,
        "firing_count": 0,
    }


def emit_graveyard_antibodies(
    ops_dir: Path | str,
    findings: Mapping[str, Any],
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    ttl_days: int = DEFAULT_AUTOPHAGY_TTL_DAYS,
    ttl_waves: int = DEFAULT_AUTOPHAGY_TTL_WAVES,
) -> dict[str, Any]:
    """Emit idempotent v2.0 HarvestedScar JSONL records into graveyard.jsonl."""
    _ = repo_root
    ops_path = Path(ops_dir)
    graveyard_path = ops_path / "graveyard.jsonl"
    cement_list, drift_list = _extract_finding_lists(findings)

    existing_ids: set[str] = set()
    existing_fps: set[str] = set()
    existing_raw = ""
    if graveyard_path.exists():
        existing_raw = graveyard_path.read_text(encoding="utf-8", errors="replace")
        for line in existing_raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, Mapping):
                for key in ("scar_id", "id"):
                    val = rec.get(key)
                    if isinstance(val, str) and val:
                        existing_ids.add(val)
                fp = rec.get("fingerprint")
                if isinstance(fp, str) and fp:
                    existing_fps.add(fp)

    now_dt = _utc_now()
    candidates: list[dict[str, Any]] = []

    for item in cement_list:
        path = _normalize_relpath(item.get("path", ""))
        if not path:
            continue
        fp = hashlib.sha256(f"cement_test|{path}".encode("utf-8")).hexdigest()
        severity = str(item.get("severity") or "P2")
        churn_ratio = item.get("churn_ratio", 0.0)
        candidates.append(
            _build_scar_record(
                kind="cement_test",
                fingerprint=fp,
                severity=severity,
                title=f"Cement test churn: {path}",
                symptom=f"{path} edited in unrelated refactors (ratio={churn_ratio})",
                symptom_pattern=path,
                advice=f"Stop coupling {path} to internal refactors; test public behavior contracts.",
                do_instead=f"Refactor {path} to assert stable interfaces or replace brittle mocks.",
                file_line=f"{path}:1",
                globs=[path],
                tags=["autophagy", "cement_test"],
                ttl_days=ttl_days,
                ttl_waves=ttl_waves,
                now_dt=now_dt,
            )
        )

    for item in drift_list:
        kind = str(item.get("kind") or "literal")
        value = str(item.get("value") or "")
        owner = _normalize_relpath(item.get("ssot_owner") or "")
        symbol = str(item.get("suggested_symbol") or _suggested_symbol(kind, value))
        if not value:
            continue
        fp = hashlib.sha256(f"ssot_drift|{kind}|{value}".encode("utf-8")).hexdigest()
        occs = list(item.get("occurrences") or [])
        globs = sorted({_normalize_relpath(o.get("path", "")) for o in occs if o.get("path")})
        first_line = occs[0].get("line", 1) if occs else 1
        file_line = f"{owner or (globs[0] if globs else 'unknown')}:{first_line}"
        candidates.append(
            _build_scar_record(
                kind="ssot_drift",
                fingerprint=fp,
                severity="P2",
                title=f"SSOT literal drift ({kind}): {symbol}",
                symptom=f"{kind} literal '{value}' duplicated across {item.get('file_count', len(globs))} files",
                symptom_pattern=value,
                advice=f"Import {symbol} from {owner} instead of duplicating {kind} literal.",
                do_instead=f"Centralize '{value}' as {symbol} in {owner} and reuse it.",
                file_line=file_line,
                globs=globs,
                tags=["autophagy", "ssot_drift", kind],
                ttl_days=ttl_days,
                ttl_waves=ttl_waves,
                now_dt=now_dt,
            )
        )

    to_append: list[dict[str, Any]] = []
    deduped_count = 0
    seen_ids = set(existing_ids)
    seen_fps = set(existing_fps)

    for rec in candidates:
        rid = rec["scar_id"]
        rfp = rec["fingerprint"]
        if rid in seen_ids or rfp in seen_fps:
            deduped_count += 1
            continue
        seen_ids.add(rid)
        seen_fps.add(rfp)
        to_append.append(rec)

    if not dry_run and to_append:
        appended_text = "\n".join(_canonical_json(r) for r in to_append) + "\n"
        if existing_raw:
            base = existing_raw.replace("\r\n", "\n").replace("\r", "\n")
            if not base.endswith("\n"):
                base += "\n"
            final_text = base + appended_text
        else:
            final_text = appended_text
        _atomic_write_text(graveyard_path, final_text)

    return {
        "graveyard_path": str(graveyard_path),
        "candidates_seen": len(candidates),
        "appended_count": len(to_append),
        "deduped_count": deduped_count,
        "dry_run": bool(dry_run),
        "scar_ids": [r["scar_id"] for r in to_append],
    }


def _is_ops_path(rel_path: str) -> bool:
    norm = _normalize_relpath(rel_path)
    return norm == ".ops" or norm.startswith(".ops/")


def build_entropy_reaper_pr_plan(
    repo_root: Path | str,
    findings: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
    branch_name: str | None = None,
    propose_pr: bool = False,
    auto_merge_safe: bool = False,
    dry_run: bool = True,
    verify_commands: Sequence[Sequence[str]] | None = None,
    entropy_threshold: float = 1.0,
) -> dict[str, Any]:
    """Build a fail-closed entropy-reaper PR plan gated by immutable rails."""
    root = Path(repo_root)
    audit_ops = None if dry_run else (Path(ops_dir) if ops_dir is not None else root / ".ops")
    cement_list, drift_list = _extract_finding_lists(findings)
    entropy_score = _compute_entropy_score(cement_list, drift_list)
    threshold_crossed = entropy_score >= entropy_threshold

    today_tag = _utc_now().strftime("%Y%m%d")
    resolved_branch = branch_name or f"refactor/autophagy-{today_tag}"

    raw_candidates: list[dict[str, Any]] = []
    for item in cement_list:
        path = _normalize_relpath(item.get("path", ""))
        if path:
            raw_candidates.append(
                {
                    "path": path,
                    "kind": "cement_test",
                    "reason": str(item.get("reason") or "cement test churn"),
                }
            )
    for item in drift_list:
        for rc in item.get("refactor_candidates") or []:
            path = _normalize_relpath(rc.get("path", ""))
            if path:
                raw_candidates.append(
                    {
                        "path": path,
                        "kind": "ssot_drift",
                        "reason": str(rc.get("reason") or "duplicate literal drift"),
                    }
                )

    safe_candidates: list[dict[str, Any]] = []
    rejected_candidates: list[dict[str, Any]] = []
    warnings: list[str] = []
    immutable_check_cache: dict[str, str | None] = {}

    for cand in raw_candidates:
        path = cand["path"]
        if _is_ops_path(path):
            rejected_candidates.append(
                {
                    "path": path,
                    "kind": cand["kind"],
                    "reason": "ops directory path is excluded from repo mutations",
                }
            )
            continue
        if path not in immutable_check_cache:
            try:
                check_path_immutable(path, repo_root=root, ops_dir=audit_ops)
                immutable_check_cache[path] = None
            except (ImmutableRailViolation, PermissionError) as exc:
                immutable_check_cache[path] = str(exc)
        violation = immutable_check_cache[path]
        if violation is not None:
            rejected_candidates.append(
                {
                    "path": path,
                    "kind": cand["kind"],
                    "reason": violation,
                }
            )
            continue
        safe_candidates.append(cand)

    immutable_rails_ok = len(rejected_candidates) == 0
    if safe_candidates:
        unique_paths = sorted({c["path"] for c in safe_candidates})
        try:
            assert_mutation_allowed(
                unique_paths,
                repo_root=root,
                ops_dir=audit_ops,
            )
        except (ImmutableRailViolation, PermissionError) as exc:
            immutable_rails_ok = False
            warnings.append(f"assert_mutation_allowed rejected safe candidates: {exc}")
            for cand in safe_candidates:
                rejected_candidates.append(
                    {
                        "path": cand["path"],
                        "kind": cand["kind"],
                        "reason": str(exc),
                    }
                )
            safe_candidates = []

    if not raw_candidates:
        status = "clean"
    elif not safe_candidates and rejected_candidates:
        status = "rejected_by_rails"
    else:
        status = "plan_ready"

    pr_proposed = False
    pr_url: str | None = None
    if propose_pr and status == "plan_ready":
        warnings.append(
            "advisory refactor candidates only; skipping empty/speculative PR creation"
        )

    verify_ok = False
    if verify_commands and pr_proposed:
        verify_ok = True
        for cmd in verify_commands:
            try:
                proc = subprocess.run(
                    list(cmd),
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    shell=False,
                    timeout=_GIT_TIMEOUT_SECONDS,
                    check=False,
                )
                if proc.returncode != 0:
                    verify_ok = False
                    warnings.append(f"verify command exited {proc.returncode}: {cmd}")
                    break
            except OSError as exc:
                verify_ok = False
                warnings.append(f"verify command failed to execute: {exc}")
                break

    auto_merge_safe_allowed = (
        bool(auto_merge_safe)
        and immutable_rails_ok
        and not rejected_candidates
        and pr_proposed
        and verify_ok
    )

    return {
        "branch_name": resolved_branch,
        "commit_title": _COMMIT_TITLE,
        "entropy_score": entropy_score,
        "threshold_crossed": threshold_crossed,
        "safe_candidates": safe_candidates,
        "rejected_immutable_rail_candidates": rejected_candidates,
        "immutable_rails_ok": immutable_rails_ok,
        "propose_pr_requested": bool(propose_pr),
        "pr_proposed": pr_proposed,
        "pr_url": pr_url,
        "auto_merge_safe_requested": bool(auto_merge_safe),
        "auto_merge_safe_allowed": auto_merge_safe_allowed,
        "auto_merged": False,
        "status": status,
        "warnings": warnings,
    }


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
    return records


def _is_active_or_qualified(state: Any) -> bool:
    normalized = str(state or "ACTIVE").strip().upper()
    return normalized in {"ACTIVE", "QUALIFIED"}


def _count_trailing_non_dominating(history: Sequence[Mapping[str, Any]]) -> int:
    count = 0
    for entry in reversed(history):
        if not isinstance(entry, Mapping):
            continue
        dominates = entry.get("pareto_dominates")
        if dominates is None:
            dominates = entry.get("dominates")
        if dominates is None:
            dominates = entry.get("on_pareto_front")
        if bool(dominates):
            break
        count += 1
    return count


def _extract_explicit_non_dominating(record: Mapping[str, Any]) -> int | None:
    for key in ("consecutive_non_dominating_releases", "non_dominating_releases"):
        val = record.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return max(0, val)
    history = record.get("release_history")
    if isinstance(history, list) and history:
        return _count_trailing_non_dominating(history)
    return None


def _build_overlay_release_histories(ops_path: Path) -> dict[str, list[dict[str, Any]]]:
    outcomes_path = ops_path / "specialization" / "role_outcomes.jsonl"
    if not outcomes_path.is_file():
        outcomes_path = ops_path / "role_outcomes.jsonl"
    records = _read_jsonl_records(outcomes_path)
    per_overlay: dict[str, dict[str, bool]] = {}
    for rec in records:
        tag = str(rec.get("release_tag") or rec.get("release") or "").strip()
        if not tag:
            continue
        raw_ids = rec.get("overlay_ids")
        if isinstance(raw_ids, list):
            ids = [str(item).strip() for item in raw_ids if str(item).strip()]
        elif rec.get("overlay_id"):
            ids = [str(rec["overlay_id"]).strip()]
        else:
            ids = []
        dominates = bool(rec.get("pareto_dominates") or rec.get("dominates"))
        for oid in ids:
            bucket = per_overlay.setdefault(oid, {})
            bucket[tag] = bucket.get(tag, False) or dominates
    return {
        oid: [{"release_tag": tag, "pareto_dominates": dom} for tag, dom in tags.items()]
        for oid, tags in per_overlay.items()
    }


def _collect_organ_entries(ops_path: Path) -> dict[str, dict[str, Any]]:
    sources = (
        ops_path / "consolidation" / "organ_release_history.jsonl",
        ops_path / "specialization" / "organ_metrics.jsonl",
        ops_path / "evolution" / "state" / "pareto_leaderboard.jsonl",
    )
    organs: dict[str, dict[str, Any]] = {}
    for source in sources:
        for rec in _read_jsonl_records(source):
            item_id = str(
                rec.get("organ_id")
                or rec.get("smartscript_id")
                or rec.get("script_id")
                or rec.get("id")
                or rec.get("name")
                or ""
            ).strip()
            if not item_id:
                continue
            raw_kind = str(rec.get("kind") or rec.get("type") or "").strip().lower()
            kind = "smartscript" if "smartscript" in raw_kind or "smartscript" in item_id.lower() else "organ"
            state = str(rec.get("state") or rec.get("status") or "ACTIVE").strip().upper() or "ACTIVE"
            entry = organs.setdefault(
                item_id,
                {"id": item_id, "kind": kind, "state": state, "explicit": None, "history": []},
            )
            entry["kind"] = kind
            entry["state"] = state
            explicit = _extract_explicit_non_dominating(rec)
            if explicit is not None:
                entry["explicit"] = explicit
            elif rec.get("release_tag") or rec.get("release"):
                dom = rec.get("pareto_dominates")
                if dom is None:
                    dom = rec.get("dominates")
                if dom is None:
                    dom = rec.get("on_pareto_front")
                if dom is None:
                    dom = rec.get("is_pareto_optimal")
                entry["history"].append(
                    {
                        "release_tag": str(rec.get("release_tag") or rec.get("release")),
                        "pareto_dominates": bool(dom),
                    }
                )
    return organs


def _make_stagnant_candidate(
    item_id: str,
    kind: str,
    state: str,
    count: int,
    threshold: int,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "kind": kind,
        "current_state": state,
        "consecutive_non_dominating_releases": count,
        "max_non_dominating_releases": threshold,
        "compost_candidate": True,
        "recommended_state": "RETIRED",
        "reason": f"non_dominating_for_{count}_consecutive_releases",
    }


def detect_stagnant_overlays_and_organs(
    ops_dir: Path | str,
    *,
    max_non_dominating_releases: int = 2,
) -> dict[str, Any]:
    """Detect active/qualified overlays and organs stagnant across consecutive releases."""
    ops_path = Path(ops_dir)
    threshold = max(1, int(max_non_dominating_releases))
    outcome_histories = _build_overlay_release_histories(ops_path)

    overlays_by_id: dict[str, dict[str, Any]] = {}
    for rec in _read_jsonl_records(ops_path / "specialization" / "overlays.jsonl"):
        oid = str(rec.get("overlay_id") or rec.get("id") or "").strip()
        if oid:
            overlays_by_id[oid] = rec

    candidates: list[dict[str, Any]] = []
    for oid, rec in overlays_by_id.items():
        state = str(rec.get("state") or rec.get("status") or "ACTIVE").strip().upper() or "ACTIVE"
        if not _is_active_or_qualified(state):
            continue
        count = _extract_explicit_non_dominating(rec)
        if count is None:
            count = _count_trailing_non_dominating(outcome_histories.get(oid, []))
        if count >= threshold:
            candidates.append(_make_stagnant_candidate(oid, "overlay", state, count, threshold))

    organs = _collect_organ_entries(ops_path)
    for item_id, entry in organs.items():
        state = entry["state"]
        if not _is_active_or_qualified(state):
            continue
        count = entry["explicit"]
        if count is None:
            count = _count_trailing_non_dominating(entry["history"])
        if count >= threshold:
            candidates.append(_make_stagnant_candidate(item_id, entry["kind"], state, count, threshold))

    candidates.sort(key=lambda item: (item["kind"], item["id"]))
    return {
        "max_non_dominating_releases": threshold,
        "overlays_inspected": len(overlays_by_id),
        "organs_inspected": len(organs),
        "stagnant_count": len(candidates),
        "stagnant_candidates": candidates,
        "compost_ids": [item["id"] for item in candidates],
    }


def run_autophagy_sweep(
    repo_root: Path | str = ".",
    *,
    ops_dir: Path | str | None = None,
    max_commits: int = 120,
    churn_threshold: float = 0.5,
    min_commits: int = 3,
    min_literal_files: int = 2,
    entropy_threshold: float = 1.0,
    dry_run: bool = True,
    emit_graveyard: bool = True,
    write_report: bool | None = None,
    report_path: Path | str | None = None,
    propose_pr: bool = False,
    auto_merge_safe: bool = False,
    ttl_days: int = DEFAULT_AUTOPHAGY_TTL_DAYS,
    ttl_waves: int = DEFAULT_AUTOPHAGY_TTL_WAVES,
    max_non_dominating_releases: int = 2,
) -> dict[str, Any]:
    """Run a full Layer 4 Sleep Autophagy sweep and return a sealed receipt."""
    start = time.perf_counter()
    root = Path(repo_root).resolve()
    resolved_ops = Path(ops_dir) if ops_dir is not None else root / ".ops"
    if write_report is None:
        write_report = (not dry_run) or (report_path is not None)

    cement = detect_cement_tests(
        root,
        max_commits=max_commits,
        churn_threshold=churn_threshold,
        min_commits=min_commits,
    )
    drift = scan_ssot_literal_drift(root, min_files=min_literal_files)
    stagnant = detect_stagnant_overlays_and_organs(
        resolved_ops,
        max_non_dominating_releases=max_non_dominating_releases,
    )
    findings = {"cement_tests": cement, "ssot_drift": drift}
    entropy_score = _compute_entropy_score(
        cement.get("cement_tests") or [],
        drift.get("literal_drifts") or [],
    )

    if emit_graveyard:
        graveyard = emit_graveyard_antibodies(
            resolved_ops,
            findings,
            repo_root=root,
            dry_run=dry_run,
            ttl_days=ttl_days,
            ttl_waves=ttl_waves,
        )
    else:
        graveyard = {
            "graveyard_path": str(resolved_ops / "graveyard.jsonl"),
            "candidates_seen": 0,
            "appended_count": 0,
            "deduped_count": 0,
            "dry_run": bool(dry_run),
            "scar_ids": [],
        }

    pr_plan = build_entropy_reaper_pr_plan(
        root,
        findings,
        ops_dir=resolved_ops,
        propose_pr=propose_pr,
        auto_merge_safe=auto_merge_safe,
        dry_run=dry_run,
        entropy_threshold=entropy_threshold,
    )

    wall_clock_ms = round((time.perf_counter() - start) * 1000.0, 2)
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "mode": "dry_run" if dry_run else "apply",
        "evaluated_utc": _format_utc(_utc_now()),
        "wall_clock_ms": wall_clock_ms,
        "repo_root": str(root),
        "entropy_score": entropy_score,
        "cement_tests": cement,
        "ssot_drift": drift,
        "stagnant_overlays_and_organs": stagnant,
        "graveyard": graveyard,
        "entropy_reaper_pr": pr_plan,
        "report_written": False,
        "all_gates_ok": bool(pr_plan["immutable_rails_ok"]),
    }

    target_report = (
        Path(report_path)
        if report_path is not None
        else resolved_ops / "consolidation" / "autophagy_report.json"
    )
    if write_report:
        report["report_written"] = True
        receipt_sha = _sha256_canonical_json(report)
        report["receipt_sha256"] = receipt_sha
        _atomic_write_text(target_report, json.dumps(report, indent=2, sort_keys=True) + "\n")
    else:
        report["receipt_sha256"] = _sha256_canonical_json(report)

    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autophagy",
        description="Layer 4 Sleep Autophagy: cement-test and SSOT literal drift sweep.",
    )
    parser.add_argument("--repo", "--repo-root", dest="repo_root", default=".")
    parser.add_argument("--ops-dir", dest="ops_dir", default=None)
    parser.add_argument("--max-commits", type=int, default=120)
    parser.add_argument("--churn-threshold", type=float, default=0.5)
    parser.add_argument("--min-commits", type=int, default=3)
    parser.add_argument("--min-literal-files", type=int, default=2)
    parser.add_argument("--entropy-threshold", type=float, default=1.0)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    mode_group.add_argument("--apply", dest="dry_run", action="store_false")
    grav_group = parser.add_mutually_exclusive_group()
    grav_group.add_argument(
        "--emit-graveyard", dest="emit_graveyard", action="store_true", default=True
    )
    grav_group.add_argument("--no-graveyard", dest="emit_graveyard", action="store_false")
    parser.add_argument("--write-report", action="store_true", default=False)
    parser.add_argument("--out", dest="report_path", default=None)
    parser.add_argument("--propose-pr", action="store_true", default=False)
    parser.add_argument("--auto-merge-safe", action="store_true", default=False)
    parser.add_argument("--json", action="store_true", default=False)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        write_report: bool | None = True if args.write_report else None
        report = run_autophagy_sweep(
            args.repo_root,
            ops_dir=args.ops_dir,
            max_commits=args.max_commits,
            churn_threshold=args.churn_threshold,
            min_commits=args.min_commits,
            min_literal_files=args.min_literal_files,
            entropy_threshold=args.entropy_threshold,
            dry_run=args.dry_run,
            emit_graveyard=args.emit_graveyard,
            write_report=write_report,
            report_path=args.report_path,
            propose_pr=args.propose_pr,
            auto_merge_safe=args.auto_merge_safe,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"autophagy error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"autophagy mode={report['mode']} "
            f"entropy={report['entropy_score']} "
            f"cement_tests={report['cement_tests']['flagged_count']} "
            f"ssot_drifts={report['ssot_drift']['drift_count']} "
            f"receipt={report['receipt_sha256'][:12]}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
