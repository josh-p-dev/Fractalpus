"""Ultra-fast (<5ms) S0 In-the-Moment Composition Reflex Hook.

Pure Python 3.10+ stdlib only, LF line endings, zero eager heavy imports,
100% safe under ``python -I -S -B`` zero-site-packages isolation.

Provides:
1. ``PortalIndex``: mtime-validated in-memory cache + inverted keyword/prefix
   lookup over compiled SmartScript portals (``.ops/smartscripts/``,
   ``smartscripts/packs/``, ``smartscripts/``, and optional Smartscript-Depot).
2. ``CompositionReflexController``: bounded per-session ring buffer and
   deterministic ``PAUSE -> EXTRACT -> VERIFY -> RESUME`` reflex state machine
   that distills recurring uncompiled shell commands into verified
   ``ExtractedPortalDraftV1`` (``smartscript.v2``) skeletons without nagging.
3. Dual interface:
   - Hook stdin JSON mode (``PreToolUse`` / ``PostToolUse``) via
     ``handle_event(payload)`` / ``main()``.
   - Direct CLI check/benchmark mode (``--command ... --repo-root ... --bench N --json``).
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import sys
import time
import uuid
from collections import deque
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from hooks._hook_envelope import (
        EventType,
        Harness,
        atomic_write_json,
        emit_response,
        format_hook_response,
        parse_hook_event,
        read_json_file,
        read_stdin_json,
        redact_secret_text,
    )
except ImportError:
    _env_path = Path(__file__).resolve().parent / "_hook_envelope.py"
    _env_spec = importlib.util.spec_from_file_location("hooks._hook_envelope", _env_path)
    if _env_spec is None or _env_spec.loader is None:
        raise ImportError(f"Cannot load _hook_envelope from {_env_path}")
    _env_mod = importlib.util.module_from_spec(_env_spec)
    sys.modules.setdefault("hooks._hook_envelope", _env_mod)
    _env_spec.loader.exec_module(_env_mod)
    EventType = _env_mod.EventType
    Harness = _env_mod.Harness
    atomic_write_json = _env_mod.atomic_write_json
    emit_response = _env_mod.emit_response
    format_hook_response = _env_mod.format_hook_response
    parse_hook_event = _env_mod.parse_hook_event
    read_json_file = _env_mod.read_json_file
    read_stdin_json = _env_mod.read_stdin_json
    redact_secret_text = _env_mod.redact_secret_text

__all__ = [
    "CompositionReflexController",
    "ExtractedPortalDraftV1",
    "PortalIndex",
    "PortalMatch",
    "PortalRecord",
    "ReflexTransitionReceipt",
    "ReflexVerificationResult",
    "clear_portal_index_cache",
    "get_portal_index",
    "handle_event",
    "main",
]

_COMMAND_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "bash",
    "shell",
    "powershell",
    "pwsh",
    "cmd",
    "execute_command",
    "exec_command",
    "terminal",
})

_COMMAND_ARG_KEYS: tuple[str, ...] = (
    "CommandLine",
    "command",
    "cmd",
    "command_line",
    "script",
)

_STOP_WORDS: frozenset[str] = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from",
    "in", "into", "is", "it", "of", "on", "or", "the", "to", "via",
    "with", "run", "running", "all", "new", "use", "using", "set",
    "get", "true", "false", "none", "null", "default", "str", "bool",
    "int", "list", "dict", "cli", "step", "steps", "workflow", "portal",
})

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")
_ALREADY_PORTAL_RE = re.compile(
    r"(?i)\b(?:fractalpus\s+(?:do|smartscripts\s+run)|smartscript_depot\s+run)\s+[a-z0-9:_/-]+"
)
_MULTI_STEP_CHAIN_RE = re.compile(r"(?:&&|\|\||;|\|)")
_OPS_CHAIN_RE = re.compile(
    r"(?i)\b(?:git\s+(?:push|pull|merge|rebase|worktree|tag|cherry-pick)|"
    r"gh\s+(?:pr|issue|release)|fractalpus\s+(?:board|train|bus\s+retire))\b"
)
_QUOTED_STR_RE = re.compile(r"""(?:"[^"]*"|'[^']*')""")
_HEX_HASH_RE = re.compile(r"\b[0-9a-fA-F]{7,40}\b")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'<>|]+")
_UNIX_HOME_RE = re.compile(r"/(?:Users|home)/[^/\s\"'<>|]+(?:/[^\s\"'<>|]*)?")
_NUM_RE = re.compile(r"\b\d+\b")
_INVENTED_CAP_RE = re.compile(
    r"\b(?:HARD_CAP_[A-Z0-9_]+|MAX_WORKERS|MAX_TABS|clamp_[a-z0-9_]*_concurrency)\b"
)
_RAW_SECRET_LEAK_RE = re.compile(
    r"(?:ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-(?:ant|proj)-[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{20,}|"
    r"AIza[0-9A-Za-z_-]{20,}|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)"
)

# Command-prefix / tool-family hints that map common ad-hoc CLI invocations to portal tokens.
_COMMAND_FAMILY_HINTS: dict[str, tuple[str, ...]] = {
    "pytest": ("pytest", "python", "verify", "pre-pr-verify", "stack-python-verify"),
    "ruff": ("ruff", "python", "verify", "pre-pr-verify", "stack-python-verify"),
    "mypy": ("mypy", "python", "verify", "stack-python-verify"),
    "flake8": ("python", "verify", "stack-python-verify"),
    "cargo": ("cargo", "rust", "verify", "stack-rust-cargo-verify"),
    "rustc": ("cargo", "rust", "verify", "stack-rust-cargo-verify"),
    "npm": ("node", "ts", "verify", "stack-node-ts-verify"),
    "pnpm": ("node", "ts", "verify", "stack-node-ts-verify"),
    "vitest": ("node", "ts", "verify", "stack-node-ts-verify"),
    "tsc": ("node", "ts", "verify", "stack-node-ts-verify"),
    "blood": ("blood", "verify", "prune", "stack-blood-verify-prune"),
    "godot": ("godot", "headless", "verify", "stack-godot-headless-verify"),
    "worktree": ("worktree", "prune", "retire", "retire-and-prune"),
    "retire": ("retire", "prune", "worktree", "retire-and-prune"),
    "board": ("board", "issue", "issues", "batch", "board-batch"),
    "podcast": ("podcast", "compile", "podcast-compile"),
}

_PORTAL_INDEX_CACHE: dict[str, PortalIndex] = {}


@dataclass(frozen=True)
class PortalRecord:
    """Indexed metadata for a compiled SmartScript portal."""

    portal_id: str
    name: str
    description: str
    path: str
    source: str
    keywords: frozenset[str] = field(default_factory=frozenset)
    prefixes: frozenset[str] = field(default_factory=frozenset)
    category: str = ""
    depot_uri: str = ""
    parameters: tuple[str, ...] = ()


@dataclass(frozen=True)
class PortalMatch:
    """Result of matching an incoming command against ``PortalIndex``."""

    portal_id: str
    portal_path: str
    confidence: float
    matched_tokens: tuple[str, ...]
    nudge: str
    elapsed_ms: float
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "portal_id": self.portal_id,
            "portal_path": self.portal_path,
            "confidence": round(self.confidence, 4),
            "matched_tokens": list(self.matched_tokens),
            "nudge": self.nudge,
            "elapsed_ms": round(self.elapsed_ms, 4),
            "source": self.source,
        }


@dataclass(frozen=True)
class ExtractedPortalDraftV1:
    """Deterministic ``smartscript.v2`` compatible draft skeleton."""

    schema_version: str
    portal_id: str
    workflow_name: str
    description: str
    source_fingerprint: str
    recurrence_count: int
    parameters: list[dict[str, Any]]
    steps: list[dict[str, Any]]
    redacted: bool = True
    s0: dict[str, Any] = field(default_factory=dict)
    s1_gate: dict[str, Any] = field(default_factory=dict)
    s2_fast: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReflexVerificationResult:
    """Deterministic verification outcome for an ``ExtractedPortalDraftV1``."""

    passed: bool
    checks: dict[str, bool]
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checks": dict(self.checks),
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class ReflexTransitionReceipt:
    """Receipt emitted by ``CompositionReflexController.observe``."""

    state: str
    transitions: tuple[str, ...]
    fingerprint: str
    normalized_command: str
    occurrence_count: int
    advisory: str = ""
    draft: ExtractedPortalDraftV1 | None = None
    verification: ReflexVerificationResult | None = None
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "transitions": list(self.transitions),
            "fingerprint": self.fingerprint,
            "normalized_command": self.normalized_command,
            "occurrence_count": self.occurrence_count,
            "advisory": self.advisory,
            "draft": self.draft.to_dict() if self.draft is not None else None,
            "verification": self.verification.to_dict() if self.verification is not None else None,
            "elapsed_ms": round(self.elapsed_ms, 4),
        }


def _tokenize_text(text: str) -> set[str]:
    if not text:
        return set()
    tokens: set[str] = set()
    for raw in _TOKEN_RE.findall(text.lower()):
        cleaned = raw.strip("._-")
        if not cleaned or len(cleaned) < 2:
            continue
        if cleaned not in _STOP_WORDS:
            tokens.add(cleaned)
        if "-" in cleaned or "_" in cleaned:
            for part in re.split(r"[-_]+", cleaned):
                if len(part) >= 2 and part not in _STOP_WORDS:
                    tokens.add(part)
    return tokens


def _extract_command_tokens(command: str) -> tuple[list[str], set[str]]:
    """Return `(ordered_head_tokens, expanded_token_set)` for a shell command."""
    stripped = command.strip()
    if not stripped:
        return [], set()
    raw_words = _TOKEN_RE.findall(stripped.lower())
    heads: list[str] = []
    tokens: set[str] = set()
    for word in raw_words:
        cleaned = word.strip("._-")
        if not cleaned or len(cleaned) < 2:
            continue
        if len(heads) < 4:
            heads.append(cleaned)
        if cleaned not in _STOP_WORDS:
            tokens.add(cleaned)
        if "-" in cleaned or "_" in cleaned:
            for part in re.split(r"[-_]+", cleaned):
                if len(part) >= 2 and part not in _STOP_WORDS:
                    tokens.add(part)
        hint_tokens = _COMMAND_FAMILY_HINTS.get(cleaned)
        if hint_tokens:
            tokens.update(hint_tokens)
    return heads, tokens


def _default_depot_packs_dir() -> Path:
    return Path.home() / ".smartscript-depot" / "packs"


def _is_multi_step_shell_chain(command: str) -> bool:
    return bool(_MULTI_STEP_CHAIN_RE.search(command))


def _resolve_depot_dir(repo_root: Path) -> Path | None:
    env_dir = os.environ.get("FRACTALPUS_SMARTSCRIPT_DEPOT_DIR", "").strip()
    if env_dir:
        cand = Path(env_dir).expanduser()
        if cand.is_dir():
            return cand
    ops_cfg = read_json_file(repo_root / ".ops" / "fractalpus.json", default=None)
    if isinstance(ops_cfg, dict):
        for key in ("smartscript_depot_dir", "depot_dir"):
            val = ops_cfg.get(key)
            if isinstance(val, str) and val.strip():
                cand = Path(val.strip()).expanduser()
                if not cand.is_absolute():
                    cand = (repo_root / cand).resolve()
                if cand.is_dir():
                    return cand
        ss_cfg = ops_cfg.get("smartscripts")
        if isinstance(ss_cfg, dict):
            val = ss_cfg.get("depot_dir")
            if isinstance(val, str) and val.strip():
                cand = Path(val.strip()).expanduser()
                if not cand.is_absolute():
                    cand = (repo_root / cand).resolve()
                if cand.is_dir():
                    return cand
    return None


class PortalIndex:
    """mtime-validated in-memory inverted index over compiled SmartScript portals."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        depot_dir: Path | str | None = None,
        depot_pack_dirs: tuple[Path | str, ...] | list[Path | str] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self._explicit_depot_dir = Path(depot_dir).resolve() if depot_dir is not None else None
        self._explicit_depot_pack_dirs: tuple[Path, ...] = tuple(
            Path(p).resolve() for p in (depot_pack_dirs or ())
        )
        self._portals: dict[str, PortalRecord] = {}
        self._inverted: dict[str, set[str]] = {}
        self._prefix_index: dict[str, set[str]] = {}
        self._dir_mtimes: dict[str, int] = {}
        self._last_built_ns: int = 0
        self.refresh(force=True)

    def _scan_roots(self) -> list[tuple[str, Path, bool]]:
        """Return `(source_label, directory, recursive)` tuples to scan."""
        roots: list[tuple[str, Path, bool]] = [
            ("ops_smartscripts", self.repo_root / ".ops" / "smartscripts", False),
            ("repo_packs", self.repo_root / "smartscripts" / "packs", True),
            ("repo_root_smartscripts", self.repo_root / "smartscripts", False),
        ]
        seen_depot: set[str] = set()
        depot_candidates: list[Path] = []
        if self._explicit_depot_dir is not None:
            depot_candidates.append(self._explicit_depot_dir)
        else:
            env_depot = _resolve_depot_dir(self.repo_root)
            if env_depot is not None:
                depot_candidates.append(env_depot)
        depot_candidates.extend(self._explicit_depot_pack_dirs)
        default_packs = _default_depot_packs_dir()
        if default_packs.is_dir():
            depot_candidates.append(default_packs)
        for cand in depot_candidates:
            if not cand.is_dir():
                continue
            key = str(cand.resolve())
            if key in seen_depot:
                continue
            seen_depot.add(key)
            roots.append(("smartscript_depot", cand, True))
        return roots

    def _compute_dir_mtimes(self) -> dict[str, int]:
        mtimes: dict[str, int] = {}
        for source_label, root_dir, recursive in self._scan_roots():
            if not root_dir.is_dir():
                continue
            try:
                mtimes[str(root_dir)] = root_dir.stat().st_mtime_ns
            except OSError:
                continue
            if recursive:
                try:
                    for sub in root_dir.iterdir():
                        if sub.is_dir():
                            try:
                                mtimes[str(sub)] = sub.stat().st_mtime_ns
                            except OSError:
                                pass
                            if source_label == "smartscript_depot":
                                for mname in ("manifest.json", "pack.json"):
                                    mpath = sub / mname
                                    if mpath.is_file():
                                        try:
                                            mtimes[str(mpath)] = mpath.stat().st_mtime_ns
                                        except OSError:
                                            pass
                        elif source_label == "smartscript_depot" and sub.name.endswith(".json"):
                            try:
                                mtimes[str(sub)] = sub.stat().st_mtime_ns
                            except OSError:
                                pass
                except OSError:
                    pass
        return mtimes

    def is_stale(self) -> bool:
        if not self._last_built_ns:
            return True
        return self._compute_dir_mtimes() != self._dir_mtimes

    def refresh(self, *, force: bool = False) -> None:
        current_mtimes = self._compute_dir_mtimes()
        if not force and self._last_built_ns and current_mtimes == self._dir_mtimes:
            return

        portals: dict[str, PortalRecord] = {}
        inverted: dict[str, set[str]] = {}
        prefix_index: dict[str, set[str]] = {}

        for source_label, root_dir, recursive in self._scan_roots():
            if not root_dir.is_dir():
                continue
            files: list[Path] = []
            try:
                if source_label == "ops_smartscripts":
                    files = sorted(root_dir.glob("*.json"))
                elif source_label == "smartscript_depot":
                    seen_files: dict[str, Path] = {}
                    for pattern in ("*.smartscript.json", "manifest.json", "pack.json"):
                        for f in root_dir.rglob(pattern):
                            seen_files[str(f)] = f
                    files = sorted(seen_files.values())
                elif recursive:
                    files = sorted(root_dir.rglob("*.smartscript.json"))
                else:
                    files = sorted(root_dir.glob("*.smartscript.json"))
            except OSError:
                continue

            for fpath in files:
                if not fpath.is_file():
                    continue
                data = read_json_file(fpath, default=None)
                if not isinstance(data, dict):
                    continue
                record = self._parse_portal_record(fpath, data, source_label)
                if record is None:
                    continue
                # Earlier sources (.ops/smartscripts) take precedence on ID collision.
                if record.portal_id in portals:
                    continue
                portals[record.portal_id] = record
                for tok in record.keywords:
                    inverted.setdefault(tok, set()).add(record.portal_id)
                for pref in record.prefixes:
                    prefix_index.setdefault(pref, set()).add(record.portal_id)

        self._portals = portals
        self._inverted = inverted
        self._prefix_index = prefix_index
        self._dir_mtimes = current_mtimes
        self._last_built_ns = time.monotonic_ns()

    def _parse_portal_record(
        self,
        fpath: Path,
        data: dict[str, Any],
        source_label: str,
    ) -> PortalRecord | None:
        raw_id = (
            data.get("skill_id")
            or data.get("portal_id")
            or data.get("id")
            or fpath.name.removesuffix(".smartscript.json").removesuffix(".json")
        )
        portal_id = str(raw_id or "").strip()
        if not portal_id:
            return None

        name = str(data.get("workflow_name") or data.get("name") or portal_id).strip()
        description = str(data.get("description") or "").strip()
        category = str(data.get("category") or "").strip().lower()

        keywords: set[str] = set()
        prefixes: set[str] = set()

        keywords.add(portal_id.lower())
        keywords.update(_tokenize_text(portal_id))
        keywords.update(_tokenize_text(name))
        keywords.update(_tokenize_text(description))
        if category:
            keywords.update(_tokenize_text(category))

        for list_key in ("keywords", "tags", "triggers", "match_commands", "commands"):
            vals = data.get(list_key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, str) and item.strip():
                        toks = _tokenize_text(item)
                        keywords.update(toks)
                        first = item.strip().lower().split()[0]
                        if first:
                            prefixes.add(first)

        steps = data.get("steps")
        if isinstance(steps, list):
            for step in steps:
                if not isinstance(step, dict):
                    continue
                for skey in ("action", "command", "tool"):
                    sval = step.get(skey)
                    if isinstance(sval, str) and sval.strip():
                        keywords.update(_tokenize_text(sval))
                        first = sval.strip().lower().split()[0]
                        if first:
                            prefixes.add(first)

        # Register portal_id stem parts as prefixes if they match known CLI families.
        for tok in list(keywords):
            if tok in _COMMAND_FAMILY_HINTS:
                prefixes.add(tok)

        try:
            rel_path = str(fpath.relative_to(self.repo_root)).replace("\\", "/")
        except ValueError:
            rel_path = str(fpath).replace("\\", "/")

        depot_uri = ""
        if source_label == "smartscript_depot":
            raw_uri = str(data.get("depot_uri") or data.get("uri") or "").strip()
            depot_uri = raw_uri if raw_uri.startswith("depot://") else f"depot://{portal_id}"

        param_names: list[str] = []
        for pkey in ("parameters", "params"):
            pvals = data.get(pkey)
            if isinstance(pvals, list):
                for item in pvals:
                    if isinstance(item, dict) and item.get("name"):
                        param_names.append(str(item["name"]).strip())
                    elif isinstance(item, str) and item.strip():
                        param_names.append(item.strip())
                break
            if isinstance(pvals, dict):
                param_names.extend(str(k).strip() for k in pvals if str(k).strip())
                break

        return PortalRecord(
            portal_id=portal_id,
            name=name,
            description=description,
            path=rel_path,
            source=source_label,
            keywords=frozenset(keywords),
            prefixes=frozenset(prefixes),
            category=category,
            depot_uri=depot_uri,
            parameters=tuple(param_names),
        )

    @property
    def portal_count(self) -> int:
        return len(self._portals)

    def get(self, portal_id: str) -> PortalRecord | None:
        return self._portals.get(portal_id)

    def match(
        self,
        command: str,
        *,
        min_confidence: float = 0.45,
        check_mtime: bool = False,
    ) -> PortalMatch | None:
        """Match an incoming shell/tool command against indexed portals in <1ms."""
        t0 = time.perf_counter_ns()
        if check_mtime:
            self.refresh(force=False)

        cmd_str = str(command or "").strip()
        if not cmd_str or _ALREADY_PORTAL_RE.search(cmd_str):
            return None

        heads, cmd_tokens = _extract_command_tokens(cmd_str)
        if not cmd_tokens:
            return None

        candidate_hits: dict[str, set[str]] = {}
        for tok in cmd_tokens:
            pids = self._inverted.get(tok)
            if pids:
                for pid in pids:
                    candidate_hits.setdefault(pid, set()).add(tok)

        if not candidate_hits:
            return None

        best_pid = ""
        best_score = 0.0
        best_tokens: tuple[str, ...] = ()

        cmd_token_denom = max(1, min(len(cmd_tokens), 6))
        for pid, matched in candidate_hits.items():
            rec = self._portals[pid]
            score = len(matched) / cmd_token_denom
            # Bonus for direct portal_id match or command-prefix hit.
            if pid.lower() in cmd_tokens:
                score += 0.45
            if any(h in rec.prefixes for h in heads):
                score += 0.30
            if rec.source == "ops_smartscripts":
                score += 0.05
            # Slight preference for more specific packs over generic bases.
            if "/bases/" in rec.path or rec.path.startswith("smartscripts/bases/"):
                score -= 0.25
            score = min(1.0, max(0.0, score))
            if score > best_score or (score == best_score and pid < best_pid):
                best_score = score
                best_pid = pid
                best_tokens = tuple(sorted(matched))

        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        if not best_pid or best_score < min_confidence:
            return None

        rec = self._portals[best_pid]
        param_hint = ""
        if rec.parameters:
            param_hint = " " + " ".join(f"--input {p}=..." for p in rec.parameters[:4])
        is_chain = _is_multi_step_shell_chain(cmd_str)
        if rec.depot_uri:
            prefer_cmd = f"smartscript_depot run {rec.depot_uri}{param_hint}"
        elif is_chain:
            prefer_cmd = f"fractalpus smartscripts run {rec.portal_id}{param_hint}"
        else:
            prefer_cmd = f"fractalpus do {rec.portal_id}"
        ops_hint = ""
        if is_chain and _OPS_CHAIN_RE.search(cmd_str):
            ops_hint = " Or delegate multi-step ops to `chief_of_staff`."
        nudge = (
            f"[COMPOSITION-REFLEX] Existing portal `{rec.portal_id}` matches this command "
            f"(confidence={best_score:.2f}, elapsed={elapsed_ms:.3f}ms, path={rec.path}). "
            f"Prefer: `{prefer_cmd}`.{ops_hint}"
        )
        return PortalMatch(
            portal_id=rec.portal_id,
            portal_path=rec.path,
            confidence=best_score,
            matched_tokens=best_tokens,
            nudge=nudge,
            elapsed_ms=elapsed_ms,
            source=rec.source,
        )


def get_portal_index(
    repo_root: Path | str,
    *,
    depot_dir: Path | str | None = None,
    depot_pack_dirs: tuple[Path | str, ...] | list[Path | str] | None = None,
    check_mtime: bool = True,
) -> PortalIndex:
    """Return a cached, mtime-validated ``PortalIndex`` for ``repo_root``."""
    resolved = str(Path(repo_root).resolve())
    depot_key = str(Path(depot_dir).resolve()) if depot_dir is not None else ""
    extra_key = "|".join(str(Path(p).resolve()) for p in (depot_pack_dirs or ()))
    cache_key = f"{resolved}|{depot_key}|{extra_key}"
    idx = _PORTAL_INDEX_CACHE.get(cache_key)
    if idx is None:
        idx = PortalIndex(resolved, depot_dir=depot_dir, depot_pack_dirs=depot_pack_dirs)
        _PORTAL_INDEX_CACHE[cache_key] = idx
    elif check_mtime:
        idx.refresh(force=False)
    return idx


def clear_portal_index_cache() -> None:
    """Clear the module-level ``PortalIndex`` cache."""
    _PORTAL_INDEX_CACHE.clear()


def _normalize_command_for_reflex(command: str) -> tuple[str, str]:
    """Normalize an ad-hoc shell command into a stable template and short fingerprint."""
    raw_cmd = str(command or "").strip()
    redacted = redact_secret_text(raw_cmd, max_len=max(len(raw_cmd) + 64, 4096))
    norm = _QUOTED_STR_RE.sub('"<arg>"', redacted)
    norm = _WIN_PATH_RE.sub("<path>", norm)
    norm = _UNIX_HOME_RE.sub("<path>", norm)
    norm = _HEX_HASH_RE.sub("<sha>", norm)
    norm = _NUM_RE.sub("<n>", norm)
    norm = " ".join(norm.split())
    fp = hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]
    return norm, fp


def _slugify_portal_id(normalized_cmd: str, fingerprint: str) -> str:
    tokens = [t for t in _TOKEN_RE.findall(normalized_cmd.lower()) if t not in ("arg", "path", "sha", "n")]
    stem = "-".join(tokens[:3]) if tokens else "adhoc"
    stem = re.sub(r"[^a-z0-9-]+", "-", stem).strip("-")[:32] or "adhoc"
    return f"reflex-{stem}-{fingerprint[:6]}"


_PENDING_NOTICES_LOCK_NAME = ".pending_pre_invocation_notices.lock"
_PENDING_NOTICES_SCHEMA_VERSION = 1
_MAX_ACKED_NOTICE_IDS = 512


@contextlib.contextmanager
def _fallback_pending_notices_lock(
    notices_path: Path,
    *,
    timeout_sec: float = 5.0,
    stale_lock_sec: float = 30.0,
) -> Iterator[Path]:
    notices_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = notices_path.parent / _PENDING_NOTICES_LOCK_NAME
    deadline = time.monotonic() + max(0.05, float(timeout_sec))
    backoff_sec = 0.005
    acquired = False
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()}:{time.time():.6f}\n".encode("ascii"))
            finally:
                os.close(fd)
            acquired = True
            break
        except (FileExistsError, PermissionError):
            try:
                st = lock_path.stat()
                if (time.time() - st.st_mtime) >= max(0.1, float(stale_lock_sec)):
                    try:
                        lock_path.unlink()
                        continue
                    except OSError:
                        pass
            except FileNotFoundError:
                continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock: {lock_path}") from None
            time.sleep(min(backoff_sec, max(0.001, deadline - time.monotonic())))
            backoff_sec = min(backoff_sec * 1.5, 0.05)
    try:
        yield lock_path
    finally:
        if acquired:
            try:
                lock_path.unlink()
            except OSError:
                pass


def _fallback_quarantine_corrupt_notices(notices_path: Path) -> Path | None:
    if not notices_path.exists():
        return None
    quarantine_path = notices_path.with_name(
        f"pending_pre_invocation_notices.corrupt.{int(time.time())}.{uuid.uuid4().hex[:12]}.json"
    )
    try:
        os.replace(notices_path, quarantine_path)
        return quarantine_path
    except OSError:
        return None


def _append_pending_notice_locked(
    repo_root: Path,
    notice: dict[str, Any],
    *,
    replace_by_key: str | None = "portal_id",
) -> None:
    try:
        from fractalpus.autopilot.subsystems.smartscript_crystallizer import (
            append_pending_pre_invocation_notice,
        )

        append_pending_pre_invocation_notice(
            repo_root,
            notice,
            replace_by_key=replace_by_key,
        )
        return
    except ImportError:
        pass

    notices_path = repo_root / ".ops" / "smartscripts" / "pending_pre_invocation_notices.json"
    entry = dict(notice)
    raw_id = entry.get("notice_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        entry["notice_id"] = uuid.uuid4().hex
    else:
        entry["notice_id"] = raw_id.strip()
    notice_id = entry["notice_id"]

    with _fallback_pending_notices_lock(notices_path):
        existing: list[dict[str, Any]] = []
        acked_ids: list[str] = []
        if notices_path.is_file():
            try:
                raw = json.loads(notices_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    existing = [dict(n) for n in raw if isinstance(n, dict)]
                elif isinstance(raw, dict):
                    raw_notices = raw.get("notices", [])
                    if isinstance(raw_notices, list):
                        existing = [dict(n) for n in raw_notices if isinstance(n, dict)]
                        raw_acked = raw.get("acked_ids", [])
                        if isinstance(raw_acked, list):
                            acked_ids = [
                                str(x) for x in raw_acked if isinstance(x, str) and x.strip()
                            ]
                    else:
                        _fallback_quarantine_corrupt_notices(notices_path)
                else:
                    _fallback_quarantine_corrupt_notices(notices_path)
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                _fallback_quarantine_corrupt_notices(notices_path)

        if notice_id in set(acked_ids) or any(item.get("notice_id") == notice_id for item in existing):
            return

        replaced = False
        if replace_by_key and entry.get(replace_by_key) is not None:
            key_val = entry.get(replace_by_key)
            for idx, item in enumerate(existing):
                if item.get(replace_by_key) == key_val:
                    existing[idx] = entry
                    replaced = True
                    break
        if not replaced:
            existing.append(entry)

        atomic_write_json(
            notices_path,
            {
                "schema_version": _PENDING_NOTICES_SCHEMA_VERSION,
                "notices": existing,
                "acked_ids": acked_ids[-_MAX_ACKED_NOTICE_IDS:],
            },
        )


    # End of pending notices WAL helper.


class CompositionReflexController:
    """Pause -> Extract -> Verify -> Resume controller for recurring ad-hoc commands."""

    def __init__(
        self,
        repo_root: Path | str | None = None,
        *,
        recurrence_threshold: int = 3,
        window_size: int = 32,
        persist: bool = True,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else None
        self.recurrence_threshold = max(2, int(recurrence_threshold))
        self.window_size = max(self.recurrence_threshold, int(window_size))
        self.persist = bool(persist)
        self._ring: deque[dict[str, Any]] = deque(maxlen=self.window_size)
        self._extracted_fingerprints: dict[str, dict[str, Any]] = {}
        self._load_state()

    @property
    def state_path(self) -> Path | None:
        if self.repo_root is None:
            return None
        return self.repo_root / ".ops" / "reflex" / "composition_reflex_state.json"

    def _load_state(self) -> None:
        if not self.persist or self.state_path is None:
            return
        data = read_json_file(self.state_path, default=None)
        if not isinstance(data, dict):
            return
        ring_items = data.get("ring")
        if isinstance(ring_items, list):
            for item in ring_items[-self.window_size :]:
                if isinstance(item, dict) and item.get("fingerprint"):
                    self._ring.append(item)
        extracted = data.get("extracted_fingerprints")
        if isinstance(extracted, dict):
            self._extracted_fingerprints = dict(extracted)

    def _save_state(self) -> None:
        if not self.persist or self.state_path is None or self.repo_root is None:
            return
        try:
            if not self.repo_root.is_dir():
                return
            payload = {
                "schema_version": 1,
                "updated_epoch": time.time(),
                "ring": list(self._ring),
                "extracted_fingerprints": self._extracted_fingerprints,
            }
            atomic_write_json(self.state_path, payload)
        except OSError:
            pass

    def _persist_verified_draft(self, draft: ExtractedPortalDraftV1) -> None:
        if not self.persist or self.repo_root is None:
            return
        try:
            drafts_dir = self.repo_root / ".ops" / "smartscripts" / "reflex_drafts"
            drafts_dir.mkdir(parents=True, exist_ok=True)
            draft_filename = f"{draft.portal_id}.smartscript.json"
            draft_path = drafts_dir / draft_filename
            atomic_write_json(draft_path, draft.to_dict())

            rel_draft_path = f".ops/smartscripts/reflex_drafts/{draft_filename}"
            new_notice: dict[str, Any] = {
                "notice_id": uuid.uuid4().hex,
                "portal_id": draft.portal_id,
                "draft_path": rel_draft_path,
                "summary": draft.description,
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            _append_pending_notice_locked(
                self.repo_root,
                new_notice,
                replace_by_key="portal_id",
            )
        except (OSError, TimeoutError):
            pass

    def _extract_draft(
        self,
        normalized_cmd: str,
        fingerprint: str,
        occurrence_count: int,
    ) -> ExtractedPortalDraftV1:
        safe_cmd = redact_secret_text(normalized_cmd, max_len=max(len(normalized_cmd) + 64, 4096))
        portal_id = _slugify_portal_id(safe_cmd, fingerprint)
        params: list[dict[str, Any]] = []
        if "<arg>" in safe_cmd:
            params.append({"name": "arg", "param_type": "str", "required": False, "default": ""})
        if "<path>" in safe_cmd:
            params.append({"name": "target_path", "param_type": "str", "required": False, "default": "."})
        steps = [
            {
                "step_index": 0,
                "step_kind": "shell_command",
                "modality": "cli",
                "action": safe_cmd,
                "params": {p["name"]: f"{{{{{p['name']}}}}}" for p in params},
            }
        ]
        s0_hook: dict[str, Any] = {
            "kind": "shell_command",
            "step_index": 0,
            "modality": "cli",
            "action": safe_cmd,
            "timeout_sec": 30,
            "on_failure": "escalate_s1",
        }
        s1_gate_hook: dict[str, Any] = {
            "enabled": True,
            "escalation_condition": "s0_nonzero_exit_or_ambiguous_output",
            "action": "classify_and_route",
            "fallback": "s2_fast",
        }
        s2_fast_hook: dict[str, Any] = {
            "enabled": True,
            "escalation_condition": "s1_gate_escalate_or_novel_failure",
            "action": "synthesize_recovery_plan",
        }
        return ExtractedPortalDraftV1(
            schema_version="smartscript.v2.1",
            portal_id=portal_id,
            workflow_name=f"Reflex Extracted: {portal_id}",
            description=f"Auto-extracted SmartScript draft for recurring command pattern ({occurrence_count}x).",
            source_fingerprint=fingerprint,
            recurrence_count=occurrence_count,
            parameters=params,
            steps=steps,
            redacted=True,
            s0=s0_hook,
            s1_gate=s1_gate_hook,
            s2_fast=s2_fast_hook,
        )

    def verify_draft(self, draft: ExtractedPortalDraftV1) -> ReflexVerificationResult:
        """Deterministically verify schema, non-empty steps, zero secret leaks, and zero invented caps."""
        serialized = json.dumps(draft.to_dict(), sort_keys=True, ensure_ascii=False)
        errors: list[str] = []

        schema_ok = draft.schema_version in ("smartscript.v2.1", "smartscript.v2") and bool(draft.portal_id.strip())
        if not schema_ok:
            errors.append("invalid_schema_or_portal_id")

        multi_tier_ok = True
        if draft.schema_version == "smartscript.v2.1":
            multi_tier_ok = (
                isinstance(draft.s0, dict)
                and bool(draft.s0)
                and isinstance(draft.s1_gate, dict)
                and bool(draft.s1_gate)
                and isinstance(draft.s2_fast, dict)
                and bool(draft.s2_fast)
            )
            if not multi_tier_ok:
                errors.append("missing_multitier_hooks")

        steps_ok = isinstance(draft.steps, list) and len(draft.steps) > 0 and all(
            isinstance(s, dict) and bool(str(s.get("action") or "").strip()) for s in draft.steps
        )
        if not steps_ok:
            errors.append("empty_or_invalid_steps")

        no_secret_leak = (
            not _RAW_SECRET_LEAK_RE.search(serialized)
            and redact_secret_text(serialized, max_len=max(len(serialized) + 64, 4096)) == serialized
        )
        if not no_secret_leak:
            errors.append("secret_leak_detected")

        no_local_user_path = not _UNIX_HOME_RE.search(serialized) and not _WIN_PATH_RE.search(serialized)
        if not no_local_user_path:
            errors.append("local_path_leak_detected")

        no_invented_caps = not _INVENTED_CAP_RE.search(serialized)
        if not no_invented_caps:
            errors.append("invented_cap_detected")

        checks = {
            "schema_ok": schema_ok,
            "multi_tier_ok": multi_tier_ok,
            "steps_ok": steps_ok,
            "no_secret_leak": no_secret_leak,
            "no_local_user_path": no_local_user_path,
            "no_invented_caps": no_invented_caps,
        }
        return ReflexVerificationResult(
            passed=all(checks.values()),
            checks=checks,
            errors=tuple(errors),
        )

    def observe(self, command: str) -> ReflexTransitionReceipt:
        """Observe an uncompiled command and advance PAUSE -> EXTRACT -> VERIFY -> RESUME when recurring."""
        t0 = time.perf_counter_ns()
        normalized_cmd, fp = _normalize_command_for_reflex(command)
        self._ring.append({
            "fingerprint": fp,
            "normalized_command": normalized_cmd,
            "ts": time.time(),
        })
        count = sum(1 for item in self._ring if item.get("fingerprint") == fp)

        if count < self.recurrence_threshold:
            self._save_state()
            elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
            return ReflexTransitionReceipt(
                state="IDLE",
                transitions=("IDLE",),
                fingerprint=fp,
                normalized_command=normalized_cmd,
                occurrence_count=count,
                elapsed_ms=elapsed_ms,
            )

        # Threshold crossed: PAUSE -> EXTRACT -> VERIFY -> RESUME
        draft = self._extract_draft(normalized_cmd, fp, count)
        verification = self.verify_draft(draft)

        if verification.passed and self.repo_root is not None and self.persist:
            self._persist_verified_draft(draft)

        # Reset recurrence counter for this fingerprint in the ring buffer so we don't nag on RESUME.
        remaining = [item for item in self._ring if item.get("fingerprint") != fp]
        self._ring.clear()
        self._ring.extend(remaining)
        self._extracted_fingerprints[fp] = {
            "portal_id": draft.portal_id,
            "verified": verification.passed,
            "extracted_epoch": time.time(),
            "recurrence_count": count,
        }
        self._save_state()

        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        status_label = "verified" if verification.passed else "needs-review"
        advisory = (
            f"[COMPOSITION-REFLEX] PAUSE->EXTRACT->VERIFY->RESUME ({status_label}): "
            f"recurring uncompiled command ({count}x) distilled into draft `{draft.portal_id}` "
            f"(fingerprint={fp}, elapsed={elapsed_ms:.3f}ms). Resuming normal execution."
        )
        return ReflexTransitionReceipt(
            state="RESUME",
            transitions=("PAUSE", "EXTRACT", "VERIFY", "RESUME"),
            fingerprint=fp,
            normalized_command=normalized_cmd,
            occurrence_count=count,
            advisory=advisory,
            draft=draft,
            verification=verification,
            elapsed_ms=elapsed_ms,
        )


def _normalize_tool_base(tool_name: Any) -> str:
    norm = str(tool_name or "").strip().lower()
    return norm.rsplit(":", 1)[-1].rsplit("/", 1)[-1]


def _extract_command_from_input(tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in _COMMAND_ARG_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, list) and val:
            return " ".join(str(x) for x in val if isinstance(x, (str, int, float)))
    return ""


def _resolve_repo_root(payload: dict[str, Any], explicit_root: Path | None = None) -> Path:
    if explicit_root is not None:
        return Path(explicit_root).resolve()
    for key in ("cwd", "workspace", "workspace_root", "workspaceRoot"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return Path(val.strip()).resolve()
    for list_key in ("workspacePaths", "workspace_paths", "workspace_roots"):
        vals = payload.get(list_key)
        if isinstance(vals, list) and vals and isinstance(vals[0], str) and vals[0].strip():
            return Path(vals[0].strip()).resolve()
    return Path.cwd().resolve()


def handle_event(
    payload: dict[str, Any],
    *,
    repo_root: Path | str | None = None,
    recurrence_threshold: int = 3,
    persist_reflex: bool = True,
) -> dict[str, Any]:
    """Evaluate a PreToolUse/PostToolUse hook payload with fail-open <5ms semantics."""
    try:
        if not isinstance(payload, dict):
            return format_hook_response(decision="allow", harness=Harness.GENERIC)

        event = parse_hook_event(payload)
        harness = event.harness
        event_type = (
            event.event_type
            if event.event_type in (EventType.PRE_TOOL_USE, EventType.POST_TOOL_USE)
            else EventType.PRE_TOOL_USE
        )

        if _normalize_tool_base(event.tool_name) not in _COMMAND_TOOLS:
            return format_hook_response(decision="allow", harness=harness, event_type=event_type)

        cmd_text = _extract_command_from_input(event.tool_input)
        if not cmd_text:
            return format_hook_response(decision="allow", harness=harness, event_type=event_type)

        ws_root = _resolve_repo_root(payload, Path(repo_root) if repo_root is not None else None)
        idx = get_portal_index(ws_root, check_mtime=True)
        match = idx.match(cmd_text)
        if match is not None:
            if harness == Harness.ANTIGRAVITY and event_type == EventType.POST_TOOL_USE:
                if persist_reflex:
                    try:
                        _append_pending_notice_locked(
                            ws_root,
                            {
                                "notice_id": uuid.uuid4().hex,
                                "portal_id": match.portal_id,
                                "summary": match.nudge,
                                "advisory": match.nudge,
                                "source": "composition_reflex_post_tool_use",
                                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            },
                            replace_by_key="portal_id",
                        )
                    except (OSError, TimeoutError):
                        pass
                return {}
            return format_hook_response(
                decision="allow",
                harness=harness,
                event_type=event_type,
                additional_context=match.nudge,
                system_message=match.nudge,
            )

        controller = CompositionReflexController(
            ws_root,
            recurrence_threshold=recurrence_threshold,
            persist=persist_reflex,
        )
        receipt = controller.observe(cmd_text)
        if receipt.advisory:
            if harness == Harness.ANTIGRAVITY and event_type == EventType.POST_TOOL_USE:
                if persist_reflex:
                    try:
                        portal_id = receipt.draft.portal_id if receipt.draft is not None else f"reflex-{receipt.fingerprint}"
                        _append_pending_notice_locked(
                            ws_root,
                            {
                                "notice_id": uuid.uuid4().hex,
                                "portal_id": portal_id,
                                "summary": receipt.advisory,
                                "advisory": receipt.advisory,
                                "source": "composition_reflex_post_tool_use",
                                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            },
                            replace_by_key="portal_id",
                        )
                    except (OSError, TimeoutError):
                        pass
                return {}
            return format_hook_response(
                decision="allow",
                harness=harness,
                event_type=event_type,
                additional_context=receipt.advisory,
                system_message=receipt.advisory,
            )

        return format_hook_response(decision="allow", harness=harness, event_type=event_type)
    except Exception:  # noqa: BLE001
        return {"decision": "allow"}


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = rank - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def _run_cli_check(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    depot_dir = Path(args.depot_dir).resolve() if args.depot_dir else None
    idx = get_portal_index(repo_root, depot_dir=depot_dir, check_mtime=True)

    # Warmup pass so benchmark measures warm S0 reflex latency.
    first_match = idx.match(args.command)
    iterations = max(1, int(args.bench))
    samples_ms: list[float] = []
    last_match = first_match
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        last_match = idx.match(args.command, check_mtime=False)
        samples_ms.append((time.perf_counter_ns() - t0) / 1_000_000.0)

    samples_sorted = sorted(samples_ms)
    p50_ms = _percentile(samples_sorted, 50.0)
    p95_ms = _percentile(samples_sorted, 95.0)
    receipt = {
        "command": args.command,
        "repo_root": str(repo_root),
        "indexed_portals": idx.portal_count,
        "iterations": iterations,
        "matched": last_match is not None,
        "match": last_match.to_dict() if last_match is not None else None,
        "p50_ms": round(p50_ms, 4),
        "p95_ms": round(p95_ms, 4),
        "min_ms": round(samples_sorted[0], 4),
        "max_ms": round(samples_sorted[-1], 4),
        "under_5ms_budget": p95_ms < 5.0,
    }
    if args.json:
        sys.stdout.write(json.dumps(receipt, indent=2) + "\n")
    else:
        if last_match is not None:
            sys.stdout.write(f"{last_match.nudge}\n")
        else:
            sys.stdout.write(f"[COMPOSITION-REFLEX] No portal match (p95={p95_ms:.4f}ms)\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entrypoint supporting both CLI benchmark/check mode and hook stdin JSON mode."""
    arg_list = sys.argv[1:] if argv is None else list(argv)
    if arg_list:
        parser = argparse.ArgumentParser(
            prog="composition_reflex_hook.py",
            description="S0 <5ms In-the-Moment Composition Reflex Hook & Benchmark CLI",
        )
        parser.add_argument("--command", required=True, help="Shell command to evaluate")
        parser.add_argument("--repo-root", default=".", help="Repository root containing smartscripts/")
        parser.add_argument("--depot-dir", default=None, help="Optional Smartscript-Depot directory")
        parser.add_argument("--bench", type=int, default=1, help="Number of warm iterations to measure")
        parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON receipt")
        parsed = parser.parse_args(arg_list)
        return _run_cli_check(parsed)

    payload = read_stdin_json(default={})
    response = handle_event(payload)
    emit_response(response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
