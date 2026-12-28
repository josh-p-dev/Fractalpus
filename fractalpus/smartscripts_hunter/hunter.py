"""Repo-specific Multi-Harness Chat-Log & Trace SmartScript Hunter.

Scans local, repo-scoped logs (Antigravity, Claude Code, Codex CLI),
``.ops/`` tool/exec receipts, and git commit history. Collaborates with
existing Fractalpus organs (``ComposableRegistry``, optional ``auto_composer``
catalog, and repo stack detection) to synthesize DRY, parameterized,
composable ``smartscript.v2`` tools tailored to any downstream repository.

Strict airgap:
- Adds hunter artifact paths to ``.git/info/exclude`` (never touches ``.gitignore``).
- Scrubs all secrets BEFORE storing or writing scan reports / tools.
- Isolates records strictly to ``repo_root``.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from fractalpus.smartscripts_hunter.airgap import (
    ensure_git_info_exclude,
    safe_write_json,
    scrub_secrets,
)
from fractalpus.smartscripts_hunter.composition_reflex import (
    build_hybrid_smartscript_v2,
)
from fractalpus.smartscripts_hunter.registry import (
    ComposableRegistry,
    ComposableTool,
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CMD_RE = re.compile(
    r"\b(?:pytest|ruff|cargo|npm|pnpm|yarn|vitest|jest|tsc|mypy|flake8|blood|git|gh|docker|make|fractalpus)\b[^\n`'\"]{0,60}",
    re.IGNORECASE,
)

DEFAULT_MAX_BYTES_PER_FILE: int = 2 * 1024 * 1024  # 2 MiB tail window
DEFAULT_MAX_LINES_PER_FILE: int = 4000
DEFAULT_MAX_SCAN_SECONDS: float = 15.0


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
    # Keep first 2-3 semantic command verbs for grouping
    return "-".join(tokens[:3])


def _extract_existing_organ_ids(repo_root: Path, registry: ComposableRegistry) -> list[str]:
    ids = [t.tool_id for t in registry.list_tools()]
    try:
        import fractalpus.smartscripts.auto_composer as ac

        for node in ac._load_smartscripts_from_index(repo_root):
            ids.append(str(node.id))
        for node in ac._load_graduated_portals(repo_root):
            ids.append(str(node.id))
        for raw in ac._NATIVE_BLOOD_VERBS:
            ids.append(str(raw.get("id", "")))
        for spec in ac.list_registered_portal_verbs():
            ids.append(str(spec.verb_id))
        for raw in ac._BUILTIN_COGNITIVE_PORTALS:
            ids.append(str(raw.get("id", "")))
    except Exception:
        pass
    try:
        import fractalpus.commands as fractalpus_commands

        for name in getattr(fractalpus_commands, "_COMMAND_SPECS", ()):
            ids.append(f"cli:{name}")
    except Exception:
        pass
    return sorted({i for i in ids if i})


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
    files_scanned: int
    records_ingested: int
    records_skipped_other_repo: int
    secrets_redacted: int
    existing_organs: list[str]
    clusters: list[WorkflowCluster]
    harnesses_seen: list[str]
    files_truncated: int = 0
    files_skipped_budget: int = 0
    budget_exceeded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "stacks": self.stacks,
            "files_scanned": self.files_scanned,
            "records_ingested": self.records_ingested,
            "records_skipped_other_repo": self.records_skipped_other_repo,
            "secrets_redacted": self.secrets_redacted,
            "existing_organs": self.existing_organs,
            "harnesses_seen": self.harnesses_seen,
            "files_truncated": self.files_truncated,
            "files_skipped_budget": self.files_skipped_budget,
            "budget_exceeded": self.budget_exceeded,
            "clusters": [c.to_dict() for c in self.clusters],
        }


def _classify_harness(path: Path) -> str:
    s = str(path).lower()
    if "claude" in s:
        return "claude_code"
    if "codex" in s:
        return "codex_cli"
    if "antigravity" in s:
        return "antigravity"
    if ".ops" in s:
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
    # Records without an explicit foreign repo path inside repo-local directories are assumed local
    return True


def _iter_candidate_log_files(repo_root: Path, log_roots: Sequence[Path] | None) -> list[Path]:
    roots: list[Path] = []
    if log_roots:
        roots.extend(Path(r).resolve() for r in log_roots)
    for rel in (".ops", ".claude", ".codex"):
        cand = repo_root / rel
        if cand.is_dir():
            roots.append(cand)
    seen: set[Path] = set()
    files: list[Path] = []
    for root in roots:
        if root.is_file():
            if root not in seen:
                seen.add(root)
                files.append(root)
            continue
        if not root.is_dir():
            continue
        for ext in ("*.jsonl", "*.log", "*.json"):
            for fp in sorted(root.glob(ext)):
                if fp.name == "composable_registry.json":
                    continue
                if fp.is_file() and fp not in seen:
                    seen.add(fp)
                    files.append(fp)
    return files


def _read_tail_lines(
    fp: Path,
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
    with fp.open("rb") as fh:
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


def scan_repo(
    repo_root: Path,
    *,
    log_roots: Sequence[Path] | None = None,
    max_git_commits: int = 50,
    write_report: bool = True,
    max_bytes_per_file: int = DEFAULT_MAX_BYTES_PER_FILE,
    max_lines_per_file: int = DEFAULT_MAX_LINES_PER_FILE,
    max_scan_seconds: float | None = DEFAULT_MAX_SCAN_SECONDS,
) -> HuntScanReport:
    """Scan local repo-scoped chat logs, ``.ops/`` receipts, and git history."""
    started_at = time.monotonic()
    deadline = (started_at + max_scan_seconds) if (max_scan_seconds is not None and max_scan_seconds >= 0) else None
    root = repo_root.resolve()
    root_norm = str(root).replace("\\", "/").lower().rstrip("/")
    ensure_git_info_exclude(root)
    registry = ComposableRegistry(root)
    stacks = _detect_repo_stacks(root)
    existing_organs = _extract_existing_organ_ids(root, registry)

    files = _iter_candidate_log_files(root, log_roots)
    pattern_counts: Counter[str] = Counter()
    pattern_harnesses: dict[str, set[str]] = defaultdict(set)
    pattern_samples: dict[str, list[str]] = defaultdict(list)
    harnesses_seen: set[str] = set()
    records_ingested = 0
    records_skipped = 0
    secrets_redacted = 0
    files_scanned = 0
    files_truncated = 0
    files_skipped_budget = 0
    budget_exceeded = False

    for idx, fp in enumerate(files):
        if deadline is not None and time.monotonic() >= deadline:
            budget_exceeded = True
            files_skipped_budget = len(files) - idx
            break
        harness = _classify_harness(fp)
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
        # Pre-filter to lines that can possibly yield a command candidate, then
        # scrub BEFORE any parsing, analysis, or storage.
        candidate_lines = [
            line
            for line in tail_lines
            if '"command"' in line or '"cmd"' in line or _CMD_RE.search(line)
        ]
        if not candidate_lines:
            continue
        scrubbed_text, n_red = scrub_secrets("\n".join(candidate_lines))
        secrets_redacted += n_red

        lines = scrubbed_text.splitlines()
        for line_idx, line in enumerate(lines):
            if deadline is not None and line_idx and (line_idx & 255) == 0 and time.monotonic() >= deadline:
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
                    for k in ("command", "cmd", "tool", "action", "message", "text"):
                        v = obj.get(k)
                        if isinstance(v, str) and v.strip():
                            matches = _CMD_RE.findall(v)
                            if matches:
                                cmd_candidates.extend(matches)
                            elif k in {"command", "cmd"}:
                                cmd_candidates.append(v.strip())
                else:
                    cmd_candidates.extend(_CMD_RE.findall(stripped))
            else:
                cmd_candidates.extend(_CMD_RE.findall(stripped))

            if cmd_candidates:
                records_ingested += 1
                harnesses_seen.add(harness)
                for cmd in cmd_candidates:
                    pat = _normalize_command_pattern(cmd)
                    if not pat:
                        continue
                    pattern_counts[pat] += 1
                    pattern_harnesses[pat].add(harness)
                    if len(pattern_samples[pat]) < 3 and cmd not in pattern_samples[pat]:
                        pattern_samples[pat].append(cmd[:120])
        if budget_exceeded:
            break

    # Lightweight git history scan for recurring CI/workflow prefixes
    remaining = (deadline - time.monotonic()) if deadline is not None else 10.0
    if max_git_commits > 0 and (root / ".git").exists() and not budget_exceeded and remaining > 0:
        try:
            proc = subprocess.run(
                ["git", "log", f"-n{max_git_commits}", "--pretty=%s"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=max(0.5, min(10.0, remaining)),
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                scrubbed_git, n_git = scrub_secrets(proc.stdout)
                secrets_redacted += n_git
                for subject in scrubbed_git.splitlines():
                    m = re.match(r"^(feat|fix|chore|ci|test|refactor|docs)(?:\(([^)]+)\))?:", subject.strip())
                    if m:
                        scope = m.group(2) or m.group(1)
                        pat = _normalize_command_pattern(f"git {m.group(1)} {scope}")
                        if pat:
                            pattern_counts[pat] += 1
                            pattern_harnesses[pat].add("git_history")
                            harnesses_seen.add("git_history")
                            if len(pattern_samples[pat]) < 3:
                                pattern_samples[pat].append(subject.strip()[:120])
        except (OSError, subprocess.SubprocessError):
            pass

    generic_verbs = {"pytest", "ruff", "cargo", "npm", "pnpm", "tsc", "mypy", "git"}
    clusters: list[WorkflowCluster] = []
    for pat, freq in sorted(pattern_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        first_tok = pat.split("-", 1)[0]
        clusters.append(
            WorkflowCluster(
                pattern_key=pat,
                frequency=freq,
                harnesses=tuple(sorted(pattern_harnesses[pat])),
                sample_commands=tuple(pattern_samples[pat]),
                suggested_params=("target", "flags") if first_tok in generic_verbs else ("target",),
                reusable_upstream=(first_tok in generic_verbs and freq >= 2),
            )
        )

    report = HuntScanReport(
        repo_root=str(root),
        stacks=stacks,
        files_scanned=files_scanned,
        records_ingested=records_ingested,
        records_skipped_other_repo=records_skipped,
        secrets_redacted=secrets_redacted,
        existing_organs=existing_organs,
        clusters=clusters,
        harnesses_seen=sorted(harnesses_seen),
        files_truncated=files_truncated,
        files_skipped_budget=files_skipped_budget,
        budget_exceeded=budget_exceeded,
    )
    if write_report:
        report_path = root / ".ops" / "smartscripts_hunter" / "latest_scan.json"
        safe_write_json(report_path, report.to_dict(), repo_root=root, scrub=True)
    return report


def synthesize_from_scan(
    repo_root: Path,
    report: HuntScanReport,
    *,
    registry: ComposableRegistry | None = None,
    min_count: int = 2,
    export_upstream_dir: Path | None = None,
) -> dict[str, Any]:
    """Synthesize DRY, parameterized, composable ``smartscript.v2`` tools from a scan report."""
    root = repo_root.resolve()
    ensure_git_info_exclude(root)
    reg = registry or ComposableRegistry(root)
    synthesized: list[dict[str, Any]] = []
    exported: list[str] = []

    for cluster in report.clusters:
        if cluster.frequency < min_count:
            continue
        short_hash = hashlib.sha256(cluster.pattern_key.encode("utf-8")).hexdigest()[:6]
        tool_id = f"hunted-{cluster.pattern_key[:32]}-{short_hash}"
        props = {p: {"type": "string"} for p in cluster.suggested_params} or {"target": {"type": "string"}}
        input_schema = {"type": "object", "properties": props, "required": ["target"]}
        output_schema = {
            "type": "object",
            "properties": {
                "result": {"type": "object"},
                "decision": {"type": "string"},
                "confidence": {"type": "number"},
            },
            "required": ["result", "decision"],
        }
        description = (
            f"Repo-hunted workflow for '{cluster.pattern_key}' "
            f"(stacks={report.stacks}, freq={cluster.frequency}, harnesses={list(cluster.harnesses)})."
        )
        dag = build_hybrid_smartscript_v2(
            tool_id,
            description,
            cluster.pattern_key,
            input_schema=input_schema,
            output_schema=output_schema,
        )
        tool = ComposableTool(
            tool_id=tool_id,
            description=description,
            input_schema=input_schema,
            output_schema=output_schema,
            dag=dag,
            tags=tuple(sorted(set(report.stacks + list(cluster.pattern_key.split("-")[:4])))),
            source="smartscript_hunter",
            lineage=(f"scan_repo:{Path(report.repo_root).name}", f"freq:{cluster.frequency}"),
            metrics={"frequency": cluster.frequency, "harnesses": list(cluster.harnesses)},
        )
        reg.register(tool, allow_overwrite=True)
        synthesized.append(tool.to_dict())

        if export_upstream_dir is not None and cluster.reusable_upstream:
            exp_path = reg.export_upstream(tool.tool_id, export_upstream_dir)
            exported.append(str(exp_path))

    return {
        "repo_root": str(root),
        "synthesized_count": len(synthesized),
        "synthesized": synthesized,
        "exported_upstream": exported,
    }
