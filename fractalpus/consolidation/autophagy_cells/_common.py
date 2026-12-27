"""Shared constants, imports, facade lookup, and low-level helpers for autophagy cells."""

from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlparse

from fractalpus.effective_work import (
    DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    STATUS_ACTIVE_EFFECTIVE,
    STATUS_ACTIVE_LOW_EFFECT,
    STATUS_INTEGRATION_GAP,
    STATUS_UNREALIZED_POTENTIAL,
    extract_comparative_evaluation_evidence,
    is_eligible_for_comparative_retirement,
    is_estimated_benefit,
    is_live_event,
    merge_comparative_evaluation_evidence,
    observed_savings,
)
from fractalpus.rsi.immutable_rails import (
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_path_immutable,
)

from . import get_facade_module


def _f(name: str, fallback: Any) -> Any:
    """Resolve a possibly monkeypatched symbol from the active facade module."""
    mod = get_facade_module()
    if mod is not None and name in mod.__dict__:
        return mod.__dict__[name]
    return fallback


SCHEMA_VERSION = "1.0"
BORAX_SHELFWARE_TAG = "BORAX_SHELFWARE_CANDIDATE"
UNREALIZED_POTENTIAL_TAG = STATUS_UNREALIZED_POTENTIAL
INTEGRATION_GAP_TAG = STATUS_INTEGRATION_GAP
ACTIVE_LOW_EFFECT_TAG = STATUS_ACTIVE_LOW_EFFECT
DEFAULT_AUTOPHAGY_TTL_DAYS = 14
DEFAULT_AUTOPHAGY_TTL_WAVES = 3
DEFAULT_REPORT_RELPATH = Path(".ops/consolidation/autophagy_report.json")

PREVENTION_GUARD_ORGAN_IDS: frozenset[str] = frozenset(
    {
        "oss_shield",
        "guard_universal_safety",
        "secret_scanner",
        "forbidden_path_guard",
        "bucket_a_safety",
        "privacy_rail",
        "immutable_rails",
        "anti_captcha_guard",
        "hook_isolation_canary",
    }
)

_OBSERVED_BENEFIT_NUMERIC_KEYS: tuple[str, ...] = (
    "archive_updates",
    "strategy_updates",
    "violations_caught",
    "findings_count",
    "collisions_prevented",
    "lanes_reordered",
    "lanes_shattered",
    "skills_activated",
    "samples_ingested",
    "worktrees_pruned",
    "candidates_evaluated",
)

_SLEEP_OUTCOMES = (
    "skills_activated",
    "samples_ingested",
    "worktrees_pruned",
    "candidates_evaluated",
)
_EFFECTIVENESS_ROW_KEYS: frozenset[str] = frozenset(
    {
        "effective",
        "effective_count",
        "invoked",
        "invoked_count",
        "measured_benefit",
    }
)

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


def _is_ops_path(rel_path: str) -> bool:
    norm = _normalize_relpath(rel_path)
    return norm == ".ops" or norm.startswith(".ops/")
