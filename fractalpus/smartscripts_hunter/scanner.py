"""Consent-gated, bounded-latency multi-harness trace & log scanner.

Scans local logs strictly within granted consent scope, scrubs secrets BEFORE
analysis or storage, enforces a hard wall-clock budget with tail-buffered reads,
and mines recurring motifs via ``smartscript_depot.mine_repeated_motifs`` plus
deterministic workflow clustering.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any

try:
    from smartscript_depot import TraceEventV1, mine_repeated_motifs

    HAS_SMARTSCRIPT_DEPOT = True
except ImportError:
    TraceEventV1 = None  # type: ignore[assignment,misc]
    mine_repeated_motifs = None  # type: ignore[assignment]
    HAS_SMARTSCRIPT_DEPOT = False

from fractalpus.smartscripts_hunter.airgap import (
    ensure_git_info_exclude,
    safe_write_json,
    scrub_secrets,
)
from fractalpus.smartscripts_hunter.consent import (
    VALID_SCOPES,
    get_consent_status,
)

MOTIF_BACKEND_NAME: str = "smartscript_depot" if HAS_SMARTSCRIPT_DEPOT else "fractalpus_v2_fallback"


@dataclass(frozen=True)
class _FallbackTraceEventV1:
    """Pure-Python fallback trace event when ``smartscript_depot`` is absent."""

    session_id: str
    step_op: str
    args_template: dict[str, Any] = field(default_factory=dict)
    effect_row: tuple[str, ...] = ()
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    ok: bool = True
    timestamp_utc: str = ""


def _fallback_mine_repeated_motifs(
    events: Sequence[Any],
    *,
    min_occurrences: int = 2,
    min_sessions: int = 1,
    min_ngram: int = 2,
    max_ngram: int = 4,
) -> list[dict[str, Any]]:
    """Pure-Python contiguous n-gram motif miner fallback."""
    if not events or min_ngram < 1 or max_ngram < min_ngram:
        return []

    by_session: dict[str, list[Any]] = defaultdict(list)
    for ev in events:
        by_session[str(ev.session_id)].append(ev)

    counts: Counter[tuple[str, ...]] = Counter()
    sessions_by_key: dict[tuple[str, ...], set[str]] = defaultdict(set)
    sample_steps_by_key: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    effects_by_key: dict[tuple[str, ...], set[str]] = defaultdict(set)

    for session_id, session_events in by_session.items():
        seq_len = len(session_events)
        upper = min(max_ngram, seq_len)
        for n in range(min_ngram, upper + 1):
            for idx in range(seq_len - n + 1):
                window = session_events[idx : idx + n]
                key = tuple(str(e.step_op) for e in window)
                counts[key] += 1
                sessions_by_key[key].add(session_id)
                if key not in sample_steps_by_key:
                    sample_steps_by_key[key] = [
                        {
                            "step_op": str(e.step_op),
                            "args_template": dict(e.args_template) if isinstance(e.args_template, dict) else {},
                            "effect_row": list(e.effect_row),
                        }
                        for e in window
                    ]
                for e in window:
                    effects_by_key[key].update(str(eff) for eff in e.effect_row)

    motifs: list[tuple[tuple[int, int, tuple[str, ...]], dict[str, Any]]] = []
    for key, occurrences in counts.items():
        session_ids = sorted(sessions_by_key[key])
        if occurrences < min_occurrences or len(session_ids) < min_sessions:
            continue
        motif_id = hashlib.sha256("->".join(key).encode("utf-8")).hexdigest()[:16]
        motifs.append(
            (
                (-occurrences, -len(key), key),
                {
                    "motif_id": motif_id,
                    "steps": sample_steps_by_key[key],
                    "occurrences": int(occurrences),
                    "session_ids": session_ids,
                    "effect_row": sorted(effects_by_key[key]),
                    "backend": "fractalpus_v2_fallback",
                },
            )
        )

    motifs.sort(key=lambda item: item[0])
    return [payload for _, payload in motifs]

DEFAULT_MAX_BYTES_PER_FILE: int = 131072
DEFAULT_MAX_LINES_PER_FILE: int = 500
DEFAULT_BUDGET_MS: int = 3000

_SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".worktrees",
        "worktrees",
        "captures",
        "runs",
        "founder_horcrux",
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "target",
        "dist",
        "build",
    }
)
_SKIP_FILENAME_EXACT: frozenset[str] = frozenset(
    {
        "latest_scan.json",
        "smartscripts_consent.json",
        "composable_registry.json",
    }
)
_ALLOWED_EXTENSIONS: frozenset[str] = frozenset({".jsonl", ".log", ".json"})

_SUBSTRING_PREFILTER_TOKENS: tuple[str, ...] = (
    '"command"',
    '"cmd"',
    '"tool"',
    '"tool_calls"',
    '"commandline"',
    "run_command",
    '"action"',
    "pytest",
    "ruff",
    "cargo",
    "npm",
    "pnpm",
    "yarn",
    "vitest",
    "jest",
    "tsc",
    "mypy",
    "flake8",
    "blood",
    "git ",
    "gh ",
    "docker",
    "make ",
    "fractalpus",
    "python",
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CMD_RE = re.compile(
    r"\b(?:pytest|ruff|cargo|npm|pnpm|yarn|vitest|jest|tsc|mypy|flake8|blood|git|gh|docker|make|fractalpus|python)\b[^\n`'\"]{0,60}",
    re.IGNORECASE,
)

_GENERIC_VERBS: frozenset[str] = frozenset(
    {"pytest", "ruff", "cargo", "npm", "pnpm", "yarn", "tsc", "mypy", "git", "python"}
)


def _detect_repo_stacks(repo_root: Path) -> list[str]:
    stacks: list[str] = []
    if (repo_root / "pyproject.toml").is_file() or (repo_root / "requirements.txt").is_file():
        stacks.append("python")
    if (repo_root / "Cargo.toml").is_file():
        stacks.append("rust")
    if (repo_root / "package.json").is_file():
        stacks.append("node_ts")
    if (repo_root / "workspace.blood").is_file() or (repo_root / "package.blood").is_file():
        stacks.append("blood")
    return stacks or ["generic"]


def _normalize_command_pattern(raw_cmd: str) -> str:
    scrubbed, _ = scrub_secrets(raw_cmd.strip())
    tokens = _TOKEN_RE.findall(scrubbed.lower())
    if not tokens:
        return ""
    return "-".join(tokens[:3])


def _classify_harness(path: Path) -> str:
    lower = str(path).lower()
    if "claude" in lower:
        return "claude_code"
    if "codex" in lower:
        return "codex_cli"
    if "antigravity" in lower:
        return "antigravity"
    if ".ops" in lower:
        return "ops_wal"
    return "local_trace"


def _record_matches_repo(obj: dict[str, Any], repo_root_norm: str) -> bool:
    for key in ("repo_root", "cwd", "workspace", "project_root", "repo"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            val_norm = val.strip().replace("\\", "/").lower().rstrip("/")
            if val_norm == repo_root_norm or val_norm.startswith(repo_root_norm + "/"):
                return True
            return False
    return True


def _line_passes_prefilter(line: str) -> bool:
    lower = line.lower()
    for token in _SUBSTRING_PREFILTER_TOKENS:
        if token in lower:
            return True
    return False


def _read_tail_lines(
    path: Path,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES_PER_FILE,
    max_lines: int = DEFAULT_MAX_LINES_PER_FILE,
) -> tuple[list[str], bool]:
    """Read up to the most recent ``max_lines`` lines within ``max_bytes`` of EOF.

    When seeking past byte 0, discards the partial leading line so JSON/regex
    parsing never operates on a truncated prefix. Returns ``(lines, truncated)``.
    """
    if max_bytes <= 0 or max_lines <= 0:
        return [], False
    truncated = False
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        file_size = fh.tell()
        if file_size == 0:
            return [], False
        if file_size > max_bytes:
            fh.seek(file_size - max_bytes, os.SEEK_SET)
            raw = fh.read(max_bytes)
            truncated = True
            newline_idx = raw.find(b"\n")
            if newline_idx != -1:
                raw = raw[newline_idx + 1 :]
            else:
                raw = b""
        else:
            fh.seek(0, os.SEEK_SET)
            raw = fh.read()
    raw_lines = raw.splitlines()
    if len(raw_lines) > max_lines:
        raw_lines = raw_lines[-max_lines:]
        truncated = True
    return [line.decode("utf-8", errors="replace") for line in raw_lines], truncated


def _scandir_flat_files(
    directory: Path,
    *,
    deadline: float | None,
    seen: set[Path],
    out: list[tuple[float, Path]],
    max_entries: int = 200,
) -> bool:
    """Non-recursively collect candidate files in a single directory."""
    if not directory.is_dir():
        return False
    count = 0
    try:
        with os.scandir(directory) as it:
            for entry in it:
                count += 1
                if (count & 31) == 0 and deadline is not None and time.monotonic() >= deadline:
                    return True
                if count > max_entries:
                    break
                name = entry.name
                if name in _SKIP_FILENAME_EXACT:
                    continue
                suffix = os.path.splitext(name)[1].lower()
                if suffix not in _ALLOWED_EXTENSIONS:
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    resolved = Path(entry.path).resolve()
                    if resolved in seen:
                        continue
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                seen.add(resolved)
                out.append((mtime, resolved))
    except OSError:
        return False
    return False


def _scandir_files(
    root: Path,
    *,
    deadline: float | None,
    seen: set[Path],
    out: list[tuple[float, Path]],
    max_depth: int = 5,
) -> bool:
    """Recursively collect candidate files via ``os.scandir`` skipping heavy dirs.

    Returns ``True`` if budget deadline was reached during discovery.
    """
    stack: list[tuple[Path, int]] = [(root, 0)]
    scanned_entries = 0
    while stack:
        if deadline is not None and time.monotonic() >= deadline:
            return True
        current_dir, depth = stack.pop()
        try:
            with os.scandir(current_dir) as it:
                for entry in it:
                    scanned_entries += 1
                    if (scanned_entries & 63) == 0 and deadline is not None and time.monotonic() >= deadline:
                        return True
                    name = entry.name
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir:
                        if name in _SKIP_DIR_NAMES:
                            continue
                        if name == "captures" and current_dir.name == ".ops":
                            continue
                        if depth < max_depth:
                            stack.append((Path(entry.path), depth + 1))
                        continue
                    if name in _SKIP_FILENAME_EXACT:
                        continue
                    suffix = os.path.splitext(name)[1].lower()
                    if suffix not in _ALLOWED_EXTENSIONS:
                        continue
                    try:
                        resolved = Path(entry.path).resolve()
                        if resolved in seen:
                            continue
                        mtime = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        continue
                    seen.add(resolved)
                    out.append((mtime, resolved))
        except OSError:
            continue
    return False


def _collect_antigravity_transcripts(
    *,
    deadline: float | None,
    seen: set[Path],
    out: list[tuple[float, Path]],
    max_entries_to_stat: int = 80,
) -> bool:
    brain_dir = Path.home() / ".gemini" / "antigravity" / "brain"
    if not brain_dir.is_dir():
        return False
    # Fast single pass: collect (dir_mtime, dir_path) without resolving symlinks or
    # probing thousands of subdirectories' nested transcript files synchronously.
    dir_entries: list[tuple[float, str]] = []
    try:
        with os.scandir(brain_dir) as it:
            for entry in it:
                if deadline is not None and time.monotonic() >= deadline:
                    return True
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    dir_mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                dir_entries.append((dir_mtime, entry.path))
    except OSError:
        return False

    dir_entries.sort(key=lambda item: -item[0])
    for dir_mtime, dir_path in dir_entries[:max_entries_to_stat]:
        if deadline is not None and time.monotonic() >= deadline:
            return True
        transcript = os.path.join(dir_path, ".system_generated", "logs", "transcript.jsonl")
        try:
            st = os.stat(transcript)
        except OSError:
            continue
        tp = Path(transcript)
        if tp in seen:
            continue
        seen.add(tp)
        out.append((st.st_mtime or dir_mtime, tp))
    return False


def _discover_candidate_files(
    repo_root: Path,
    *,
    scope: str,
    extra_roots: Sequence[Path] | None,
    deadline: float | None,
) -> tuple[list[Path], bool]:
    seen: set[Path] = set()
    repo_local: list[tuple[float, Path]] = []
    external: list[tuple[float, Path]] = []
    budget_hit = False

    # Hard discovery budget: reserve at most 30% of remaining wall-clock budget
    # for discovery, leaving >= 70% for tail-buffered file reading & motif mining.
    discovery_deadline: float | None = deadline
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return [], True
        discovery_deadline = time.monotonic() + (remaining * 0.30)

    def _add_root(
        candidate: Path,
        target_list: list[tuple[float, Path]],
        max_depth: int = 3,
        local_deadline: float | None = None,
    ) -> None:
        effective_dl = local_deadline if local_deadline is not None else discovery_deadline
        if effective_dl is not None and time.monotonic() >= effective_dl:
            return
        if candidate.is_file():
            try:
                resolved = candidate.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    target_list.append((candidate.stat().st_mtime, resolved))
            except OSError:
                pass
        elif candidate.is_dir():
            _scandir_files(
                candidate,
                deadline=effective_dl,
                seen=seen,
                out=target_list,
                max_depth=max_depth,
            )

    # Caller-provided explicit roots always allowed under an active scope.
    if extra_roots:
        for raw_root in extra_roots:
            _add_root(Path(raw_root), repo_local, max_depth=3)

    # ops_wal_only: flat non-recursive scan of .ops/ and targeted direct subdirs
    # (NEVER recursively crawl .ops/worktrees, .ops/captures, .ops/runs, etc.)
    ops_dir = repo_root / ".ops"
    if ops_dir.is_dir():
        _scandir_flat_files(ops_dir, deadline=discovery_deadline, seen=seen, out=repo_local)
        for sub_name in ("rsi", "telemetry", "smartscripts"):
            sub_dir = ops_dir / sub_name
            if sub_dir.is_dir():
                _scandir_flat_files(sub_dir, deadline=discovery_deadline, seen=seen, out=repo_local)
        # Bounded 1-level scan of newest .ops/shifts/ dirs only if discovery budget remains.
        shifts_dir = ops_dir / "shifts"
        if shifts_dir.is_dir() and (discovery_deadline is None or time.monotonic() < discovery_deadline):
            shift_dirs: list[tuple[float, Path]] = []
            try:
                with os.scandir(shifts_dir) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                shift_dirs.append((entry.stat(follow_symlinks=False).st_mtime, Path(entry.path)))
                        except OSError:
                            continue
            except OSError:
                pass
            shift_dirs.sort(key=lambda item: -item[0])
            for _, sdir in shift_dirs[:15]:
                if discovery_deadline is not None and time.monotonic() >= discovery_deadline:
                    break
                _scandir_flat_files(sdir, deadline=discovery_deadline, seen=seen, out=repo_local, max_entries=30)

    # repo_scoped_transcripts: add repo .claude/ and .codex/ FIRST before any home scans.
    if scope in {"repo_scoped_transcripts", "full_antigravity_local", "multi_harness_all"}:
        for rel in (".claude", ".codex"):
            sub = repo_root / rel
            if sub.is_dir():
                _add_root(sub, repo_local, max_depth=2)

    if scope in {"repo_scoped_transcripts", "full_antigravity_local", "multi_harness_all"}:
        if discovery_deadline is None or time.monotonic() < discovery_deadline:
            _collect_antigravity_transcripts(
                deadline=discovery_deadline,
                seen=seen,
                out=external,
            )

    # multi_harness_all: add user-home ~/.claude/ and ~/.codex/ with bounded depth
    if scope == "multi_harness_all":
        for home_rel in (".claude", ".codex"):
            if discovery_deadline is not None and time.monotonic() >= discovery_deadline:
                break
            home_sub = Path.home() / home_rel
            if home_sub.is_dir():
                _add_root(home_sub, external, max_depth=2, local_deadline=discovery_deadline)

    if deadline is not None and time.monotonic() >= deadline:
        budget_hit = True

    repo_local.sort(key=lambda item: (-item[0], str(item[1])))
    external.sort(key=lambda item: (-item[0], str(item[1])))
    # Prioritize repo-local traces ahead of external home transcripts so local WALs
    # are never starved when a user has thousands of home transcript directories.
    return [p for _, p in repo_local] + [p for _, p in external], budget_hit


@dataclass
class WorkflowCluster:
    """Recurring multi-step or tool workflow discovered inside a repo."""

    pattern_key: str
    frequency: int
    harnesses: tuple[str, ...] = field(default_factory=tuple)
    sample_commands: tuple[str, ...] = field(default_factory=tuple)
    suggested_params: tuple[str, ...] = field(default_factory=tuple)
    reusable_upstream: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "pattern_key": self.pattern_key,
            "frequency": self.frequency,
            "harnesses": list(self.harnesses),
            "sample_commands": list(self.sample_commands),
            "suggested_params": list(self.suggested_params),
            "reusable_upstream": self.reusable_upstream,
        }


@dataclass
class HuntScanReport:
    """Structured output from :func:`scan_repo`."""

    repo_root: str
    stacks: list[str]
    elapsed_ms: float
    budget_ms: int
    files_scanned: int
    files_truncated: int
    files_skipped_budget: int
    budget_exceeded: bool
    events_extracted: int
    records_ingested: int
    records_skipped_other_repo: int
    secrets_redacted: int
    clusters: list[WorkflowCluster]
    motifs: list[dict[str, Any]]
    consent_scope: str | None
    consent_status: str
    harnesses_seen: list[str]
    scrubbed: bool = True
    motif_backend: str = field(default_factory=lambda: MOTIF_BACKEND_NAME)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "stacks": list(self.stacks),
            "elapsed_ms": round(float(self.elapsed_ms), 3),
            "budget_ms": int(self.budget_ms),
            "files_scanned": int(self.files_scanned),
            "files_truncated": int(self.files_truncated),
            "files_skipped_budget": int(self.files_skipped_budget),
            "budget_exceeded": bool(self.budget_exceeded),
            "events_extracted": int(self.events_extracted),
            "records_ingested": int(self.records_ingested),
            "records_skipped_other_repo": int(self.records_skipped_other_repo),
            "secrets_redacted": int(self.secrets_redacted),
            "clusters": [c.to_dict() for c in self.clusters],
            "motifs": list(self.motifs),
            "consent_scope": self.consent_scope,
            "consent_status": self.consent_status,
            "harnesses_seen": list(self.harnesses_seen),
            "scrubbed": bool(self.scrubbed),
            "motif_backend": self.motif_backend,
        }


def _file_in_home_antigravity(path: Path) -> bool:
    norm = str(path).replace("\\", "/").lower()
    return "/.gemini/antigravity/brain/" in norm


def scan_repo(
    repo_root: Path | str,
    *,
    scope: str | None = None,
    budget_ms: int | None = None,
    max_scan_seconds: float | None = None,
    log_roots: Sequence[Path] | None = None,
    extra_roots: Sequence[Path] | None = None,
    max_git_commits: int = 0,
    write_report: bool = True,
    max_bytes_per_file: int = DEFAULT_MAX_BYTES_PER_FILE,
    max_lines_per_file: int = DEFAULT_MAX_LINES_PER_FILE,
    global_consent_path: Path | None = None,
) -> HuntScanReport:
    """Scan local trace/log sources strictly respecting consent and time budget."""
    started_at = time.monotonic()
    if budget_ms is not None:
        effective_budget_ms = max(0, int(budget_ms))
    elif max_scan_seconds is not None:
        effective_budget_ms = max(0, int(float(max_scan_seconds) * 1000.0))
    else:
        effective_budget_ms = DEFAULT_BUDGET_MS
    # Leave a small safety margin when budget >= 500ms so finalization/sorting
    # finishes strictly under effective_budget_ms.
    margin_s = 0.15 if effective_budget_ms >= 500 else 0.0
    deadline = started_at + max(0.0, (effective_budget_ms / 1000.0) - margin_s)

    root = Path(repo_root).resolve()
    root_norm = str(root).replace("\\", "/").lower().rstrip("/")
    repo_name_lower = root.name.lower()
    stacks = _detect_repo_stacks(root)

    consent_info = get_consent_status(root, global_path=global_consent_path)
    consent_status = str(consent_info["status"])
    consent_scope = consent_info["scope"]

    if scope is not None:
        if scope not in VALID_SCOPES:
            raise ValueError(f"Invalid scope {scope!r}. Expected one of: {VALID_SCOPES}")
        effective_scope: str | None = scope
    elif consent_status == "granted" and consent_scope in VALID_SCOPES:
        effective_scope = consent_scope
    else:
        effective_scope = None

    # Respect unasked/revoked consent: do not scan or scrape any logs.
    if effective_scope is None:
        elapsed_ms = (time.monotonic() - started_at) * 1000.0
        report = HuntScanReport(
            repo_root=str(root),
            stacks=stacks,
            elapsed_ms=elapsed_ms,
            budget_ms=effective_budget_ms,
            files_scanned=0,
            files_truncated=0,
            files_skipped_budget=0,
            budget_exceeded=False,
            events_extracted=0,
            records_ingested=0,
            records_skipped_other_repo=0,
            secrets_redacted=0,
            clusters=[],
            motifs=[],
            consent_scope=consent_scope,
            consent_status=consent_status,
            harnesses_seen=[],
            scrubbed=True,
        )
        if write_report:
            ensure_git_info_exclude(root)
            report_path = root / ".ops" / "smartscripts_hunter" / "latest_scan.json"
            safe_write_json(report_path, report.to_dict(), repo_root=root, scrub=True)
        return report

    combined_roots: list[Path] = []
    if log_roots:
        combined_roots.extend(Path(r) for r in log_roots)
    if extra_roots:
        combined_roots.extend(Path(r) for r in extra_roots)

    files, budget_exceeded = _discover_candidate_files(
        root,
        scope=effective_scope,
        extra_roots=combined_roots or None,
        deadline=deadline,
    )

    pattern_counts: Counter[str] = Counter()
    pattern_harnesses: dict[str, set[str]] = defaultdict(set)
    pattern_samples: dict[str, list[str]] = defaultdict(list)
    harnesses_seen: set[str] = set()
    trace_events: list[Any] = []
    events_extracted = 0
    records_skipped = 0
    secrets_redacted = 0
    files_scanned = 0
    files_truncated = 0
    files_skipped_budget = 0
    now_ts = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    for idx, fp in enumerate(files):
        if time.monotonic() >= deadline:
            budget_exceeded = True
            files_skipped_budget = len(files) - idx
            break

        harness = _classify_harness(fp)
        is_home_ag = _file_in_home_antigravity(fp)
        try:
            tail_lines, was_truncated = _read_tail_lines(
                fp,
                max_bytes=max_bytes_per_file,
                max_lines=max_lines_per_file,
            )
        except OSError:
            continue

        files_scanned += 1
        if was_truncated:
            files_truncated += 1
        if not tail_lines:
            continue

        # For repo_scoped_transcripts, skip home Antigravity logs that don't mention this repo.
        if effective_scope == "repo_scoped_transcripts" and is_home_ag:
            joined_lower = "\n".join(tail_lines).lower()
            if root_norm not in joined_lower and repo_name_lower not in joined_lower:
                records_skipped += 1
                continue

        # Fast substring pre-filter BEFORE regex.
        candidate_lines = [line for line in tail_lines if _line_passes_prefilter(line)]
        if not candidate_lines:
            continue

        # Strict secret scrubbing BEFORE parsing, analysis, or storage.
        scrubbed_text, n_red = scrub_secrets("\n".join(candidate_lines))
        secrets_redacted += n_red

        session_id = f"{harness}:{fp.stem}"
        for line_idx, line in enumerate(scrubbed_text.splitlines()):
            if line_idx and (line_idx & 127) == 0 and time.monotonic() >= deadline:
                budget_exceeded = True
                files_skipped_budget = len(files) - (idx + 1)
                break
            stripped = line.strip()
            if not stripped:
                continue

            cmd_candidates: list[str] = []
            if stripped.startswith("{") and stripped.endswith("}"):
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    obj = None
                if isinstance(obj, dict):
                    if not _record_matches_repo(obj, root_norm):
                        records_skipped += 1
                        continue
                    for key in ("command", "cmd", "tool", "action", "message", "text"):
                        val = obj.get(key)
                        if isinstance(val, str) and val.strip():
                            matches = _CMD_RE.findall(val)
                            if matches:
                                cmd_candidates.extend(matches)
                            elif key in {"command", "cmd"}:
                                cmd_candidates.append(val.strip())
                    # Extract real Antigravity PLANNER_RESPONSE.tool_calls entries
                    tool_calls = obj.get("tool_calls")
                    if not isinstance(tool_calls, list):
                        planner_resp = obj.get("planner_response")
                        if isinstance(planner_resp, dict):
                            tool_calls = planner_resp.get("tool_calls")
                    if isinstance(tool_calls, list):
                        for tc in tool_calls:
                            if not isinstance(tc, dict):
                                continue
                            fn_obj = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                            tc_name = str(
                                tc.get("name")
                                or tc.get("tool_name")
                                or fn_obj.get("name")
                                or ""
                            ).strip()
                            raw_args = (
                                tc.get("arguments")
                                or tc.get("args")
                                or fn_obj.get("arguments")
                            )
                            args_dict: dict[str, Any] = {}
                            if isinstance(raw_args, dict):
                                args_dict = raw_args
                            elif isinstance(raw_args, str) and raw_args.strip().startswith("{"):
                                try:
                                    parsed_args = json.loads(raw_args)
                                    if isinstance(parsed_args, dict):
                                        args_dict = parsed_args
                                except json.JSONDecodeError:
                                    pass
                            cmd_val = (
                                args_dict.get("CommandLine")
                                or args_dict.get("command")
                                or args_dict.get("cmd")
                            )
                            if isinstance(cmd_val, str) and cmd_val.strip():
                                matches = _CMD_RE.findall(cmd_val)
                                if matches:
                                    cmd_candidates.extend(matches)
                                else:
                                    cmd_candidates.append(cmd_val.strip())
                            elif tc_name:
                                cmd_candidates.append(tc_name)
                else:
                    cmd_candidates.extend(_CMD_RE.findall(stripped))
            else:
                cmd_candidates.extend(_CMD_RE.findall(stripped))

            if not cmd_candidates:
                continue

            events_extracted += 1
            harnesses_seen.add(harness)
            for cmd in cmd_candidates:
                pat = _normalize_command_pattern(cmd)
                if not pat:
                    continue
                pattern_counts[pat] += 1
                pattern_harnesses[pat].add(harness)
                if len(pattern_samples[pat]) < 3 and cmd not in pattern_samples[pat]:
                    pattern_samples[pat].append(cmd[:120])
                if len(trace_events) < 2000:
                    event_cls = TraceEventV1 if HAS_SMARTSCRIPT_DEPOT and TraceEventV1 is not None else _FallbackTraceEventV1
                    trace_events.append(
                        event_cls(
                            session_id=session_id,
                            step_op=pat,
                            args_template={"command": cmd[:120]},
                            effect_row=("read_trace",),
                            latency_ms=0.0,
                            cost_usd=0.0,
                            ok=True,
                            timestamp_utc=f"{now_ts}",
                        )
                    )
        if budget_exceeded:
            break

    # Optional lightweight git commit subject scan
    remaining_s = deadline - time.monotonic()
    if max_git_commits > 0 and (root / ".git").exists() and not budget_exceeded and remaining_s > 0.05:
        try:
            proc = subprocess.run(
                ["git", "log", f"-n{max_git_commits}", "--pretty=%s"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=max(0.1, min(2.0, remaining_s)),
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                scrubbed_git, n_git = scrub_secrets(proc.stdout)
                secrets_redacted += n_git
                for subject in scrubbed_git.splitlines():
                    match = re.match(
                        r"^(feat|fix|chore|ci|test|refactor|docs)(?:\(([^)]+)\))?:",
                        subject.strip(),
                    )
                    if match:
                        scope_tok = match.group(2) or match.group(1)
                        pat = _normalize_command_pattern(f"git {match.group(1)} {scope_tok}")
                        if pat:
                            pattern_counts[pat] += 1
                            pattern_harnesses[pat].add("git_history")
                            harnesses_seen.add("git_history")
                            if len(pattern_samples[pat]) < 3:
                                pattern_samples[pat].append(subject.strip()[:120])
        except (OSError, subprocess.SubprocessError):
            pass

    motifs: list[dict[str, Any]] = []
    if trace_events and time.monotonic() < deadline:
        try:
            if HAS_SMARTSCRIPT_DEPOT and mine_repeated_motifs is not None:
                mined = mine_repeated_motifs(
                    trace_events,
                    min_occurrences=2,
                    min_sessions=1,
                    min_ngram=2,
                    max_ngram=4,
                )
                motifs = [m.to_dict() for m in mined]
            else:
                motifs = _fallback_mine_repeated_motifs(
                    trace_events,
                    min_occurrences=2,
                    min_sessions=1,
                    min_ngram=2,
                    max_ngram=4,
                )
        except Exception:
            motifs = []

    clusters: list[WorkflowCluster] = []
    for pat, freq in sorted(pattern_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        first_tok = pat.split("-", 1)[0]
        clusters.append(
            WorkflowCluster(
                pattern_key=pat,
                frequency=freq,
                harnesses=tuple(sorted(pattern_harnesses[pat])),
                sample_commands=tuple(pattern_samples[pat]),
                suggested_params=("target", "flags") if first_tok in _GENERIC_VERBS else ("target",),
                reusable_upstream=(first_tok in _GENERIC_VERBS and freq >= 2),
            )
        )

    elapsed_ms = (time.monotonic() - started_at) * 1000.0
    report = HuntScanReport(
        repo_root=str(root),
        stacks=stacks,
        elapsed_ms=elapsed_ms,
        budget_ms=effective_budget_ms,
        files_scanned=files_scanned,
        files_truncated=files_truncated,
        files_skipped_budget=files_skipped_budget,
        budget_exceeded=budget_exceeded,
        events_extracted=events_extracted,
        records_ingested=events_extracted,
        records_skipped_other_repo=records_skipped,
        secrets_redacted=secrets_redacted,
        clusters=clusters,
        motifs=motifs,
        consent_scope=effective_scope,
        consent_status=consent_status,
        harnesses_seen=sorted(harnesses_seen),
        scrubbed=True,
    )
    if write_report:
        ensure_git_info_exclude(root)
        report_path = root / ".ops" / "smartscripts_hunter" / "latest_scan.json"
        safe_write_json(report_path, report.to_dict(), repo_root=root, scrub=True)
    return report


__all__ = [
    "DEFAULT_BUDGET_MS",
    "DEFAULT_MAX_BYTES_PER_FILE",
    "DEFAULT_MAX_LINES_PER_FILE",
    "HAS_SMARTSCRIPT_DEPOT",
    "MOTIF_BACKEND_NAME",
    "HuntScanReport",
    "WorkflowCluster",
    "_read_tail_lines",
    "scan_repo",
]
