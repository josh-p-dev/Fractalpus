"""Constants, schemas, regexes, locks, and sibling loader for graveyard_cells."""
from __future__ import annotations

import importlib.util
import pathlib
import re
import sys
import threading
from typing import Any, Callable

try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - non-Windows
    _msvcrt = None  # type: ignore[assignment]

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

def _resolve_scripts_dir() -> pathlib.Path:
    """Resolve bundled/checkout scripts dir cleanly in both checkouts and wheels."""
    try:
        from fractalpus._paths import get_plugin_root

        root = get_plugin_root()
        if (root / "scripts").is_dir():
            return root / "scripts"
    except Exception:
        pass
    pkg_dir = pathlib.Path(__file__).resolve().parent.parent
    bundled = pkg_dir / "_plugin_root" / "scripts"
    if bundled.is_dir():
        return bundled
    return pkg_dir.parent / "scripts"


_THIS_DIR = _resolve_scripts_dir()


def get_facade_module() -> Any | None:
    """Return the loaded scripts.graveyard_graph facade module if present."""
    return sys.modules.get("scripts.graveyard_graph") or sys.modules.get("graveyard_graph")


def _import_sibling_loader():
    try:
        from fractalpus._paths import load_plugin_script

        return load_plugin_script("_sibling_loader").load_sibling_module
    except (ImportError, OSError, AttributeError):  # pragma: no cover - script-mode import fallback
        _spec = importlib.util.spec_from_file_location("_sibling_loader", _THIS_DIR / "_sibling_loader.py")
        if _spec is None or _spec.loader is None:
            raise ImportError(f"Cannot load sibling loader from {_THIS_DIR}")
        _mod = importlib.util.module_from_spec(_spec)
        sys.modules.setdefault("_sibling_loader", _mod)
        _spec.loader.exec_module(_mod)
        return _mod.load_sibling_module


_load_sibling_module = _import_sibling_loader()
config_loader = _load_sibling_module("config_loader")

# ---------------------------------------------------------------------------
# Constants & Schemas
# ---------------------------------------------------------------------------

VALID_GRAVEYARD_TRUST_TIERS: frozenset[str] = frozenset({"receipt_verified", "unverified_note"})
VALID_GRAVEYARD_SOURCES: frozenset[str] = frozenset({
    "tool_failure",
    "ci_failure",
    "astra_catch",
    "deopt_bailout",
    "manual",
})
VALID_ANTIBODY_STATES: frozenset[str] = frozenset({
    "candidate",
    "active",
    "hardened_by_test",
    "superseded",
    "expired",
})
VALID_SEVERITIES: frozenset[str] = frozenset({"P0", "P1", "P2"})
VALID_GRAVEYARD_EVENTS: frozenset[str] = frozenset({
    "scar",
    "hit",
    "prevented",
    "harden",
    "supersede",
    "quarantine",
    "expire",
})
SEVERITY_WEIGHTS: dict[str, float] = {"P0": 10.0, "P1": 5.0, "P2": 2.0}
MAX_ANTIBODY_ADVICE_CHARS = 1200
TREG_MIN_FIRINGS = 10
TREG_MAX_OVERRIDE_RATIO = 0.15

TYPED_BLACKBOARD_KINDS = frozenset({"contract", "blocker", "discovery", "graveyard"})
LEGACY_BLACKBOARD_KINDS = frozenset({"unblock", "warning", "note"})
VALID_BLACKBOARD_KINDS = TYPED_BLACKBOARD_KINDS | LEGACY_BLACKBOARD_KINDS
VALID_BLACKBOARD_STATUSES = frozenset({"open", "resolved", "superseded", "active"})
BLACKBOARD_TYPED_SCHEMAS: dict[str, frozenset[str]] = {
    "contract": frozenset({"boundary", "interface", "owner", "frozen"}),
    "blocker": frozenset({"blocked_slot", "owner", "issue", "workaround"}),
    "discovery": frozenset({"evidence", "file_line", "confidence"}),
    "graveyard": frozenset({
        "hypothesis",
        "hypothesis_tested",
        "falsified_by",
        "falsifying_receipt",
        "boundary_conditions",
        "do_instead",
        "signature",
        "files_touched",
    }),
}

GRAVEYARD_JSONL_RELPATH = pathlib.Path(".ops") / "graveyard.jsonl"
DEFAULT_GRAVEYARD_RELPATH = GRAVEYARD_JSONL_RELPATH
GRAVEYARD_INDEX_RELPATH = pathlib.Path(".ops") / "graveyard_scars_index.json"
GRAVEYARD_SCHEMA_VERSION = "2.0"
GRAVEYARD_INDEX_SCHEMA_VERSION = "2.0"
DEFAULT_MAX_INJECTED_SCARS = 32
DEFAULT_MAX_INJECTED_CHARS = 16384
DEFAULT_MAX_ACTIVE_SCARS = 5000
DEFAULT_FRICTION_CANDIDATES_RELPATH = pathlib.Path(".ops") / "runtime" / "friction_candidates.jsonl"
DEFAULT_RSI_EVENTS_RELPATH = pathlib.Path(".ops") / "rsi" / "events.jsonl"

# Recall defaults
DEFAULT_MAX_ITEMS = 100
DEFAULT_MAX_CHARS = 32768

# Consult defaults
DEFAULT_GH_LIMIT = 50
DEFAULT_MAX_MATCHES = 200
DEFAULT_GH_TIMEOUT_S = 30
GhRunner = Callable[..., tuple[int, str, str]]

_BLACKBOARD_SEQ_LOCK = threading.Lock()
_BLACKBOARD_LAST_NS = 0
_BLACKBOARD_SEQ = 0
_GRAVEYARD_APPEND_LOCK = threading.Lock()

_HEX_PREFIX_RE = re.compile(r"0x[0-9a-fA-F]+")
_LONG_HEX_RE = re.compile(r"\b[0-9a-fA-F]{8,}\b")
_SHA256_HEX_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")
_RECEIPT_EXIT_RE = re.compile(r"\b(?:exit(?:[_\s-]?code)?|rc)\s*[=:]?\s*\d+\b", re.IGNORECASE)
_RECEIPT_CMD_FAIL_RE = re.compile(
    r"\b(?:pytest|unittest|cargo\s+test|go\s+test|npm\s+test)\b.*\b(?:fail(?:ed|ure)?|error|exit|rc)\b",
    re.IGNORECASE,
)
_RECEIPT_JSON_KEY_HINTS = ("receipt", "exit", "sha", "digest", "command", "cmd", "rc")
_LINE_COLON_RE = re.compile(r":\d+")
_LINE_WORD_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_DIGITS_4PLUS_RE = re.compile(r"\b\d{4,}\b")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9._-]+")
_TOKEN_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "not", "was", "are",
    "has", "have", "had", "but", "all", "any", "can", "use", "run", "when",
    "after", "before", "into", "over", "under", "via", "new", "old", "true",
    "false", "none", "null", "error", "failed", "failure",
})
