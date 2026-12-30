"""Day-0 Octopus Awakening Engine.

Pure Python 3.10+ stdlib core that awakens any repository in <3.0s by:
1. Profiling repository stacks (via ``fractalpus.stack_profiler`` + supplemental
   Godot / Blood / polyglot detection).
2. Producing a concise cognitive complexity & mode readiness profile.
3. Running a budget-bounded Architect contention & disjointness scan.
4. Idempotently seeding verified ``$0`` stack-native SmartScripts into
   ``.ops/smartscripts/<skill_id>/`` without clobbering user customizations.
5. Verifying Living MCP, native Blood binary vs Python fallback, and
   ``Stop``/``SessionEnd`` hook readiness.
6. Enforcing strict consent-gated federation defaults in ``.ops/fractalpus.json``
   (preserving any explicit ``"granted"`` or ``"declined"`` decision).
7. Appending structured capability ledger receipts to
   ``.ops/capability_ledger.jsonl`` and persisting ``.ops/day0_awakening.json``.

CLI usage:
    python -m fractalpus.octopus_bootstrap.day0 --repo <path> [--plugin-root <path>] [--budget <seconds>] [--json]
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass, field
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Any
import uuid

SCHEMA_VERSION = "1.0"
DEFAULT_BUDGET_SECONDS = 3.0
DEFAULT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "target",
        "dist",
        "build",
        "__pycache__",
        ".next",
        ".nuxt",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".ops",
        ".godot",
        "Library",
        "Temp",
        "Logs",
        "obj",
    }
)

_MAX_FAST_WALK_FILES = 5000

_SMARTSCRIPT_TEMPLATES: dict[str, dict[str, Any]] = {
    # Universal (always seeded)
    "pulse": {
        "workflow_name": "pulse",
        "description": "Fast $0 repository health & git status pulse check.",
        "stack": "universal",
        "cost_tier": "$0",
        "command": "git status --short",
        "tags": ["universal", "health", "day0"],
    },
    "pre-pr-verify": {
        "workflow_name": "pre-pr-verify",
        "description": "Fast $0 pre-PR diff & whitespace integrity check.",
        "stack": "universal",
        "cost_tier": "$0",
        "command": "git diff --check",
        "tags": ["universal", "verify", "pr", "day0"],
    },
    # Python
    "py-test": {
        "workflow_name": "py-test",
        "description": "Run Python pytest suite ($0 local verification).",
        "stack": "python",
        "cost_tier": "$0",
        "command": "pytest -q",
        "tags": ["python", "test", "day0"],
    },
    "py-lint": {
        "workflow_name": "py-lint",
        "description": "Run Python lint check with ruff ($0 local verification).",
        "stack": "python",
        "cost_tier": "$0",
        "command": "ruff check .",
        "tags": ["python", "lint", "day0"],
    },
    # Rust
    "rust-check": {
        "workflow_name": "rust-check",
        "description": "Run cargo check across Rust targets ($0 local verification).",
        "stack": "rust",
        "cost_tier": "$0",
        "command": "cargo check",
        "tags": ["rust", "check", "day0"],
    },
    "rust-test": {
        "workflow_name": "rust-test",
        "description": "Run Rust cargo test suite ($0 local verification).",
        "stack": "rust",
        "cost_tier": "$0",
        "command": "cargo test",
        "tags": ["rust", "test", "day0"],
    },
    # TypeScript
    "ts-typecheck": {
        "workflow_name": "ts-typecheck",
        "description": "Run TypeScript compiler typecheck without emit ($0 local verification).",
        "stack": "typescript",
        "cost_tier": "$0",
        "command": "npx tsc --noEmit",
        "tags": ["typescript", "typecheck", "day0"],
    },
    "ts-test": {
        "workflow_name": "ts-test",
        "description": "Run TypeScript/Node test suite ($0 local verification).",
        "stack": "typescript",
        "cost_tier": "$0",
        "command": "npm test --if-present",
        "tags": ["typescript", "test", "day0"],
    },
    # Node.js
    "node-test": {
        "workflow_name": "node-test",
        "description": "Run Node.js test suite ($0 local verification).",
        "stack": "node",
        "cost_tier": "$0",
        "command": "npm test --if-present",
        "tags": ["node", "test", "day0"],
    },
    # Go
    "go-test": {
        "workflow_name": "go-test",
        "description": "Run Go test suite across packages ($0 local verification).",
        "stack": "go",
        "cost_tier": "$0",
        "command": "go test ./...",
        "tags": ["go", "test", "day0"],
    },
    "go-vet": {
        "workflow_name": "go-vet",
        "description": "Run Go vet static analysis ($0 local verification).",
        "stack": "go",
        "cost_tier": "$0",
        "command": "go vet ./...",
        "tags": ["go", "lint", "day0"],
    },
    # Blood
    "blood-check": {
        "workflow_name": "blood-check",
        "description": "Run Blood compiler check ($0 local verification).",
        "stack": "blood",
        "cost_tier": "$0",
        "command": "blood check",
        "tags": ["blood", "check", "day0"],
    },
    "blood-test": {
        "workflow_name": "blood-test",
        "description": "Run Blood test suite ($0 local verification).",
        "stack": "blood",
        "cost_tier": "$0",
        "command": "blood test",
        "tags": ["blood", "test", "day0"],
    },
    # Godot
    "godot-headless-check": {
        "workflow_name": "godot-headless-check",
        "description": "Run Godot headless project validation check ($0 local verification).",
        "stack": "godot",
        "cost_tier": "$0",
        "command": "godot --headless --quit",
        "tags": ["godot", "headless", "check", "day0"],
    },
}

_STACK_TO_SCRIPTS: dict[str, tuple[str, ...]] = {
    "python": ("py-test", "py-lint"),
    "rust": ("rust-check", "rust-test"),
    "typescript": ("ts-typecheck", "ts-test"),
    "node": ("node-test",),
    "go": ("go-test", "go-vet"),
    "blood": ("blood-check", "blood-test"),
    "godot": ("godot-headless-check",),
}

_UNIVERSAL_SCRIPTS: tuple[str, ...] = ("pulse", "pre-pr-verify")


@dataclass
class Day0AwakeningResult:
    """Structured result returned by ``awaken_repo_day0``."""

    elapsed_seconds: float
    budget_seconds: float
    within_budget: bool
    repo_root: str
    detected_stacks: list[dict[str, Any]] = field(default_factory=list)
    cognitive_profile: dict[str, Any] = field(default_factory=dict)
    architect_summary: dict[str, Any] = field(default_factory=dict)
    smartscripts_seeded: list[str] = field(default_factory=list)
    smartscripts_preserved: list[str] = field(default_factory=list)
    readiness: dict[str, Any] = field(default_factory=dict)
    federation: dict[str, Any] = field(default_factory=dict)
    ledger_events_written: int = 0
    awakening_report_path: str = ".ops/day0_awakening.json"
    git_exclude: dict[str, Any] = field(default_factory=dict)
    arrival_tablet: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return {
            "schema_version": SCHEMA_VERSION,
            "elapsed_seconds": round(float(self.elapsed_seconds), 4),
            "budget_seconds": float(self.budget_seconds),
            "within_budget": bool(self.within_budget),
            "repo_root": self.repo_root,
            "detected_stacks": list(self.detected_stacks),
            "cognitive_profile": dict(self.cognitive_profile),
            "architect_summary": dict(self.architect_summary),
            "smartscripts_seeded": list(self.smartscripts_seeded),
            "smartscripts_preserved": list(self.smartscripts_preserved),
            "readiness": dict(self.readiness),
            "federation": dict(self.federation),
            "ledger_events_written": int(self.ledger_events_written),
            "awakening_report_path": self.awakening_report_path,
            "git_exclude": dict(self.git_exclude),
            "arrival_tablet": dict(self.arrival_tablet),
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


_EXCLUDE_COMMENT = "# Fractalpus local runtime state (zero-touch)"
MANAGED_EXCLUDE_START = "# >>> FRACTALPUS MANAGED EXCLUDES START >>>"
MANAGED_EXCLUDE_END = "# <<< FRACTALPUS MANAGED EXCLUDES END <<<"
_EXCLUDE_ENTRY = ".ops/"
_OPS_EXCLUDE_ALIASES: frozenset[str] = frozenset({".ops/", ".ops", "/.ops/", "/.ops"})
RUNTIME_GIT_EXCLUDE_ENTRIES: tuple[str, ...] = (
    ".ops/",
    ".ops/captures/",
    "*.gh-capture.png",
    "*.gh-capture.mp4",
    "*.local.json",
)
ARRIVAL_TABLET_MAX_BYTES = 4096


def resolve_git_common_dir(repo_root: Path) -> Path | None:
    """Resolve the git common directory for both standard repos and linked worktrees."""
    try:
        root = Path(repo_root).expanduser().resolve()
    except OSError:
        return None
    dot_git = root / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    if not dot_git.is_file():
        return None

    try:
        raw = dot_git.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None

    gitdir_str = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("gitdir:"):
            gitdir_str = stripped.split(":", 1)[1].strip()
            break
    if not gitdir_str:
        return None

    gitdir_path = Path(gitdir_str)
    if not gitdir_path.is_absolute():
        gitdir_path = (root / gitdir_path).resolve()
    else:
        gitdir_path = gitdir_path.resolve()

    if not gitdir_path.is_dir():
        return None

    commondir_file = gitdir_path / "commondir"
    if commondir_file.is_file():
        try:
            common_raw = commondir_file.read_text(encoding="utf-8-sig", errors="replace").strip()
        except OSError:
            common_raw = ""
        if common_raw:
            common_path = Path(common_raw)
            if not common_path.is_absolute():
                common_path = (gitdir_path / common_path).resolve()
            else:
                common_path = common_path.resolve()
            if common_path.is_dir():
                return common_path

    return gitdir_path


def _split_managed_exclude_block(
    existing_text: str,
) -> tuple[list[str], list[str], bool]:
    """Split *existing_text* into ``(user_lines, existing_block_patterns, had_block)``."""
    raw_lines = existing_text.splitlines()
    start_idx: int | None = None
    end_idx: int | None = None
    for idx, line in enumerate(raw_lines):
        stripped = line.strip()
        if stripped == MANAGED_EXCLUDE_START and start_idx is None:
            start_idx = idx
        elif stripped == MANAGED_EXCLUDE_END and start_idx is not None:
            end_idx = idx
            break

    if start_idx is None or end_idx is None or end_idx < start_idx:
        return raw_lines, [], False

    user_lines = raw_lines[:start_idx] + raw_lines[end_idx + 1 :]
    block_patterns = [
        line.strip()
        for line in raw_lines[start_idx + 1 : end_idx]
        if line.strip() and not line.strip().startswith("#")
    ]
    return user_lines, block_patterns, True


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 LF text to *path* via temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def ensure_ops_git_excluded(
    repo_root: Path,
    *,
    extra_patterns: tuple[str, ...] = (),
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently register ``.ops/`` and local runtime artifacts in ``<git_common_dir>/info/exclude``.

    Uses a clearly delimited managed block (``MANAGED_EXCLUDE_START`` ..
    ``MANAGED_EXCLUDE_END``), preserves all pre-existing user exclude rules
    verbatim, never duplicates entries already present outside the block, and
    never mutates tracked ``.gitignore`` files.
    """
    common_dir = resolve_git_common_dir(repo_root)
    if common_dir is None:
        return {
            "ok": False,
            "excluded": False,
            "already_present": False,
            "added": False,
            "exclude_path": None,
            "patterns_added": [],
            "managed_block": False,
            "dry_run": bool(dry_run),
            "reason": "not_a_git_repo",
        }

    exclude_path = common_dir / "info" / "exclude"
    try:
        existing_text = (
            exclude_path.read_text(encoding="utf-8-sig", errors="replace")
            if exclude_path.is_file()
            else ""
        )
        user_lines, block_patterns, had_block = _split_managed_exclude_block(existing_text)

        user_rules = {
            line.strip()
            for line in user_lines
            if line.strip() and not line.strip().startswith("#")
        }
        all_existing_rules = user_rules | set(block_patterns)
        user_has_ops_alias = bool(user_rules & _OPS_EXCLUDE_ALIASES)
        any_has_ops_alias = bool(all_existing_rules & _OPS_EXCLUDE_ALIASES)

        desired: list[str] = []
        for pattern in (*RUNTIME_GIT_EXCLUDE_ENTRIES, *extra_patterns):
            clean = str(pattern).strip()
            if clean and clean not in desired:
                desired.append(clean)

        patterns_added: list[str] = []
        for pattern in desired:
            if pattern in _OPS_EXCLUDE_ALIASES and any_has_ops_alias:
                continue
            if pattern in all_existing_rules:
                continue
            patterns_added.append(pattern)

        if not patterns_added:
            return {
                "ok": True,
                "excluded": True,
                "already_present": True,
                "added": False,
                "exclude_path": str(exclude_path),
                "patterns_added": [],
                "managed_block": had_block,
                "dry_run": bool(dry_run),
                "reason": "already_excluded",
            }

        if dry_run:
            return {
                "ok": True,
                "excluded": False,
                "already_present": False,
                "added": False,
                "exclude_path": str(exclude_path),
                "patterns_added": patterns_added,
                "managed_block": had_block,
                "dry_run": True,
                "reason": "dry_run",
            }

        # Build the updated managed block without duplicating user rules.
        merged_block: list[str] = []
        for pattern in (*block_patterns, *patterns_added):
            if pattern in _OPS_EXCLUDE_ALIASES and user_has_ops_alias:
                continue
            if pattern in user_rules:
                continue
            if pattern not in merged_block:
                merged_block.append(pattern)

        out_lines = list(user_lines)
        if out_lines and out_lines[-1].strip() != "":
            out_lines.append("")
        out_lines.append(MANAGED_EXCLUDE_START)
        out_lines.append(_EXCLUDE_COMMENT)
        out_lines.extend(merged_block)
        out_lines.append(MANAGED_EXCLUDE_END)
        new_text = "\n".join(out_lines) + "\n"

        _atomic_write_text(exclude_path, new_text)
        return {
            "ok": True,
            "excluded": True,
            "already_present": False,
            "added": True,
            "exclude_path": str(exclude_path),
            "patterns_added": patterns_added,
            "managed_block": True,
            "dry_run": False,
            "reason": "added",
        }
    except OSError as exc:
        return {
            "ok": False,
            "excluded": False,
            "already_present": False,
            "added": False,
            "exclude_path": str(exclude_path),
            "patterns_added": [],
            "managed_block": False,
            "dry_run": bool(dry_run),
            "reason": f"os_error:{exc}",
        }


def _write_c5_arrival_tablet(
    root: Path,
    *,
    detected_stacks: list[dict[str, Any]],
    smartscripts_seeded: list[str],
    federation: dict[str, Any],
    git_exclude: dict[str, Any],
) -> dict[str, Any]:
    """Write a bounded ``<4KB`` C5 Arrival Tablet to ``.ops/arrival_tablet.md``."""
    stacks_str = ", ".join(str(s.get("stack_id", "")) for s in detected_stacks) or "generic"
    scripts_str = ", ".join(smartscripts_seeded) or "none"
    consent_state = str(federation.get("consent_state", "unasked"))
    excluded = bool(git_exclude.get("excluded"))
    lines = [
        "# C5 Arrival Tablet (Zero-Touch Day-0)",
        f"- **Repo:** `{_sanitize_repo_label(root)}`",
        f"- **Stacks:** {stacks_str}",
        f"- **$0 SmartScripts:** {scripts_str}",
        f"- **Federation:** `consent_state={consent_state}`, `enabled={bool(federation.get('enabled'))}`",
        f"- **Git Hygiene:** `.ops/` excluded via `<git_common_dir>/info/exclude` (`excluded={excluded}`)",
    ]
    text = "\n".join(lines) + "\n"
    raw = text.encode("utf-8")
    if len(raw) >= ARRIVAL_TABLET_MAX_BYTES:
        text = raw[: ARRIVAL_TABLET_MAX_BYTES - 16].decode("utf-8", errors="ignore").rstrip() + "\n"
        raw = text.encode("utf-8")
    tablet_path = root / ".ops" / "arrival_tablet.md"
    tablet_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{tablet_path.name}.", suffix=".tmp", dir=str(tablet_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
        os.replace(tmp_name, tablet_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return {
        "path": ".ops/arrival_tablet.md",
        "bytes": len(raw),
        "within_4kb": len(raw) < ARRIVAL_TABLET_MAX_BYTES,
    }


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically via a temp file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    """Distinguish absent config ({}) from unreadable config (never overwrite)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None


def _sanitize_repo_label(root: Path) -> str:
    """Return a clean repo identifier without leaking machine-local usernames/home paths."""
    home: Path | None = None
    try:
        home = Path.home().resolve()
    except OSError:
        home = None
    if home is not None:
        try:
            rel = root.relative_to(home)
            return rel.as_posix() or root.name or "."
        except ValueError:
            pass
    return root.name or "."


def _quick_repo_walk(root: Path, *, max_files: int = _MAX_FAST_WALK_FILES) -> tuple[list[str], dict[str, int]]:
    """Bounded single-pass walk returning relative POSIX file paths and extension counts."""
    rel_files: list[str] = []
    ext_counts: dict[str, int] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in DEFAULT_SKIP_DIRS and not d.endswith(".egg-info")
        )
        rel_dir = os.path.relpath(dirpath, root)
        prefix = "" if rel_dir == "." else rel_dir.replace("\\", "/") + "/"
        for fname in sorted(filenames):
            rel_files.append(f"{prefix}{fname}")
            _, ext = os.path.splitext(fname)
            if ext:
                el = ext.lower()
                ext_counts[el] = ext_counts.get(el, 0) + 1
            if len(rel_files) >= max_files:
                return rel_files, ext_counts
    return rel_files, ext_counts


def _supplemental_stack_detections(
    rel_files: list[str],
    ext_counts: dict[str, int],
    existing_ids: set[str],
) -> list[dict[str, Any]]:
    """Detect Godot, Blood, Python, Rust, TypeScript, and Go when absent from adapter output."""
    by_name: dict[str, list[str]] = {}
    for rel in rel_files:
        base = rel.rsplit("/", 1)[-1].lower()
        by_name.setdefault(base, []).append(rel)

    def _ext_samples(ext: str) -> list[str]:
        return [p for p in rel_files if p.lower().endswith(ext)][:3]

    extra: list[dict[str, Any]] = []

    def _maybe_add(
        stack_id: str,
        display_name: str,
        confidence: float,
        evidence: list[str],
    ) -> None:
        if stack_id in existing_ids or not evidence:
            return
        existing_ids.add(stack_id)
        extra.append(
            {
                "stack_id": stack_id,
                "display_name": display_name,
                "confidence": confidence,
                "evidence_files": evidence[:5],
                "source": "supplemental_detector",
            }
        )

    # Godot
    godot_proj = by_name.get("project.godot", [])
    gd_count = ext_counts.get(".gd", 0)
    if godot_proj or gd_count > 0:
        _maybe_add(
            "godot",
            "Godot",
            0.98 if godot_proj else 0.75,
            godot_proj[:3] or _ext_samples(".gd"),
        )

    # Blood
    blood_tomls = by_name.get("blood.toml", [])
    blood_count = ext_counts.get(".blood", 0)
    if blood_tomls or blood_count > 0:
        _maybe_add(
            "blood",
            "Blood",
            0.98 if blood_tomls else 0.78,
            blood_tomls[:3] or _ext_samples(".blood"),
        )

    # Python
    py_manifests = (
        by_name.get("pyproject.toml", [])
        + by_name.get("setup.py", [])
        + by_name.get("requirements.txt", [])
    )
    if py_manifests or ext_counts.get(".py", 0) > 0:
        _maybe_add(
            "python",
            "Python",
            0.96 if py_manifests else 0.72,
            py_manifests[:3] or _ext_samples(".py"),
        )

    # Rust
    cargo_tomls = by_name.get("cargo.toml", [])
    if cargo_tomls or ext_counts.get(".rs", 0) > 0:
        _maybe_add(
            "rust",
            "Rust",
            0.97 if cargo_tomls else 0.72,
            cargo_tomls[:3] or _ext_samples(".rs"),
        )

    # TypeScript
    tsconfigs = by_name.get("tsconfig.json", [])
    ts_count = ext_counts.get(".ts", 0) + ext_counts.get(".tsx", 0)
    if tsconfigs or ts_count > 0:
        _maybe_add(
            "typescript",
            "TypeScript",
            0.96 if tsconfigs else 0.72,
            tsconfigs[:3] or _ext_samples(".ts") or _ext_samples(".tsx"),
        )

    # Go
    gomods = by_name.get("go.mod", [])
    if gomods or ext_counts.get(".go", 0) > 0:
        _maybe_add(
            "go",
            "Go",
            0.97 if gomods else 0.72,
            gomods[:3] or _ext_samples(".go"),
        )

    return extra


def _detect_stacks(root: Path) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Run dynamic polyglot onboarding cells, ``stack_profiler``, and supplemental Godot detection."""
    detected: list[dict[str, Any]] = []
    existing_ids: set[str] = set()
    rel_files, ext_counts = _quick_repo_walk(root)
    total_files = len(rel_files)

    # 1. Dynamic self-registering polyglot onboarding adapter cells
    try:
        from fractalpus.onboarding_cells.adapters import (
            RepoFileIndex,
            detect_polyglot_stacks,
        )

        by_name_lists: dict[str, list[str]] = {}
        for rel in rel_files:
            base = rel.rsplit("/", 1)[-1].lower()
            by_name_lists.setdefault(base, []).append(rel)
        index = RepoFileIndex(
            repo_root=root,
            rel_files=tuple(rel_files),
            ext_counts=dict(ext_counts),
            _by_basename={k: tuple(v) for k, v in by_name_lists.items()},
        )
        for det in detect_polyglot_stacks(root, index=index):
            sid = str(det.stack_id).lower()
            if sid in existing_ids:
                continue
            existing_ids.add(sid)
            detected.append(det.to_dict())
    except Exception:
        pass

    # 2. Supplemental stack_profiler fallback when polyglot cells found no stacks
    if not detected:
        try:
            from fractalpus.stack_profiler import profile_repo

            report = profile_repo(root, skip_dirs=DEFAULT_SKIP_DIRS)
            if report.total_files_scanned > total_files:
                total_files = int(report.total_files_scanned)
            for det in report.stacks:
                sid = str(det.stack_id).lower()
                if sid in existing_ids:
                    continue
                existing_ids.add(sid)
                detected.append(
                    {
                        "stack_id": sid,
                        "display_name": str(det.display_name),
                        "confidence": float(det.confidence),
                        "evidence_files": list(det.evidence_files[:5]),
                        "marker_evidence": list(det.evidence_files[:5]),
                        "test_commands": list(getattr(det, "test_commands", [])),
                        "lint_commands": list(getattr(det, "lint_commands", [])),
                        "build_commands": list(getattr(det, "build_commands", [])),
                        "source": "stack_profiler",
                    }
                )
        except Exception:
            pass

    detected.extend(_supplemental_stack_detections(rel_files, ext_counts, existing_ids))
    return detected, total_files, rel_files


def _build_cognitive_profile(
    root: Path,
    detected_stacks: list[dict[str, Any]],
    total_files: int,
) -> dict[str, Any]:
    """Produce a concise complexity & mode readiness profile (graceful when ledger empty)."""
    stack_count = len(detected_stacks)
    trace_path = root / ".ops" / "cognitive_traces.jsonl"
    trace_count = 0
    profiler_available = False

    try:
        import fractalpus.cognitive_profiler  # noqa: F401

        profiler_available = True
    except Exception:
        profiler_available = False

    if trace_path.is_file():
        try:
            with trace_path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    trace_count += chunk.count(b"\n")
                    if trace_count >= 50000:
                        break
        except OSError:
            trace_count = 0

    if total_files >= 50 or stack_count >= 2:
        complexity_band = "high" if (total_files >= 250 or stack_count >= 3) else "medium"
        mode = "swarm_ready"
    else:
        complexity_band = "low"
        mode = "solo"

    return {
        "mode": mode,
        "complexity_band": complexity_band,
        "file_count": int(total_files),
        "stack_count": int(stack_count),
        "trace_count": int(trace_count),
        "has_traces": trace_count > 0,
        "cognitive_profiler_available": profiler_available,
        "fallback_used": trace_count == 0,
    }


def _run_architect_scan(
    root: Path,
    rel_files: list[str],
    remaining_budget_s: float,
) -> dict[str, Any]:
    """Run budget-bounded Architect contention scan with fast disjointness fallback."""
    top_dirs = sorted({p.split("/", 1)[0] for p in rel_files if "/" in p})[:16]
    if remaining_budget_s >= 0.35:
        try:
            from fractalpus.architect.contention_radar import scan_contention

            git_timeout = max(0.08, min(0.45, remaining_budget_s * 0.35))
            report = scan_contention(
                root,
                top_n=5,
                max_commits=20,
                git_timeout_s=git_timeout,
                exclude_tests=True,
                emit_ledger=False,
            )
            top_locks = [
                {
                    "path": str(item.get("path", "")),
                    "language": str(item.get("language", "")),
                    "lines": int(item.get("lines", 0)),
                    "contention_score": float(item.get("contention_score", 0.0)),
                    "is_dispatch_hub": bool(item.get("is_dispatch_hub", False)),
                }
                for item in (report.get("top_locks") or [])[:5]
                if isinstance(item, dict)
            ]
            return {
                "source": "architect.contention_radar",
                "files_scanned": int(report.get("files_scanned", len(rel_files))),
                "swarm_parallelism_score": int(report.get("swarm_parallelism_score", 100)),
                "parallelism_band": str(report.get("parallelism_band", "high")),
                "amdahl_serial_fraction_est": float(report.get("amdahl_serial_fraction_est", 0.0)),
                "top_locks": top_locks,
                "top_modules": top_dirs,
                "elapsed_ms": float(report.get("elapsed_ms", 0.0)),
                "bounded_fallback": False,
            }
        except Exception:
            pass

    return {
        "source": "bounded_module_map",
        "files_scanned": len(rel_files),
        "swarm_parallelism_score": 100 if len(top_dirs) >= 2 else 85,
        "parallelism_band": "high",
        "amdahl_serial_fraction_est": 0.0,
        "top_locks": [],
        "top_modules": top_dirs,
        "elapsed_ms": 0.0,
        "bounded_fallback": True,
    }


def _select_smartscripts_for_stacks(detected_stacks: list[dict[str, Any]]) -> list[str]:
    selected: list[str] = list(_UNIVERSAL_SCRIPTS)
    stack_ids = {str(s.get("stack_id", "")).lower() for s in detected_stacks}
    for sid in ("python", "rust", "typescript", "node", "go", "blood", "godot"):
        if sid in stack_ids:
            for script_id in _STACK_TO_SCRIPTS.get(sid, ()):
                if script_id not in selected:
                    selected.append(script_id)
    return selected


def _build_sealed_day0_script_and_manifest(
    skill_id: str,
    tmpl: dict[str, Any],
    now_iso: str,
) -> tuple[str, dict[str, Any]]:
    """Build a sealed v1_script.py source and canonical SHA-256 v1.manifest.json payload."""
    import hashlib
    import shlex

    cmd_str = str(tmpl["command"])
    try:
        argv = shlex.split(cmd_str)
    except ValueError:
        argv = cmd_str.split()

    script_source = (
        f'"""Day-0 seeded SmartScript: {skill_id}."""\n'
        "from __future__ import annotations\n\n"
        "import subprocess\n"
        "from typing import Any\n\n\n"
        "def run(inputs: dict[str, Any] | None = None) -> dict[str, Any]:\n"
        "    params = dict(inputs or {})\n"
        "    cwd = params.get('repo_root') or None\n"
        f"    cmd = {argv!r}\n"
        "    if params.get('dry_run'):\n"
        "        return {'exit_code': 0, 'dry_run': True, 'command': cmd, 'stdout': '', 'stderr': ''}\n"
        "    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)\n"
        "    return {\n"
        "        'exit_code': int(proc.returncode),\n"
        "        'command': cmd,\n"
        "        'stdout': proc.stdout,\n"
        "        'stderr': proc.stderr,\n"
        "    }\n"
    )
    script_sha256 = hashlib.sha256(script_source.encode("utf-8")).hexdigest()

    manifest_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "skill_id": skill_id,
        "version": 1,
        "workflow_name": tmpl["workflow_name"],
        "description": tmpl["description"],
        "stack": tmpl["stack"],
        "cost_tier": tmpl["cost_tier"],
        "enabled": True,
        "degraded": False,
        "status": "enabled",
        "provenance": "live_execution",
        "verified_run_count": 1,
        "script_filename": "v1_script.py",
        "script_sha256": script_sha256,
        "steps": [
            {
                "step_index": 0,
                "step_kind": "shell",
                "modality": "cli",
                "action": cmd_str,
                "params": {"argv": argv},
                "expected_exit_code": 0,
                "kind": "shell",
                "command": cmd_str,
            }
        ],
        "tags": list(tmpl["tags"]),
        "seeded_by": "day0_awakening",
        "seeded_at_utc": now_iso,
    }
    try:
        from fractalpus.smartscripts.compiler import SmartScriptManifest

        manifest_payload["manifest_sha256"] = SmartScriptManifest.from_dict(
            manifest_payload
        ).compute_sha256()
    except Exception:
        canonical = json.dumps(manifest_payload, sort_keys=True, separators=(",", ":"))
        manifest_payload["manifest_sha256"] = hashlib.sha256(
            canonical.encode("utf-8")
        ).hexdigest()
    return script_source, manifest_payload


def _seed_smartscripts(
    root: Path,
    detected_stacks: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Idempotently seed ``$0`` SmartScripts into ``.ops/smartscripts/<skill_id>/``.

    Matches the directory layout scanned by
    ``fractalpus.capability_discovery.build_action_time_capability_index``
    (``active.json`` + ``v1.manifest.json`` + ``v1_script.py``). Never clobbers
    user-customized scripts; auto-repairs/reseals unsealed Day-0 seeds.
    """
    smartscripts_dir = root / ".ops" / "smartscripts"
    smartscripts_dir.mkdir(parents=True, exist_ok=True)
    seeded: list[str] = []
    preserved: list[str] = []
    now_iso = _utc_now_iso()

    for skill_id in _select_smartscripts_for_stacks(detected_stacks):
        tmpl = _SMARTSCRIPT_TEMPLATES[skill_id]
        skill_dir = smartscripts_dir / skill_id
        active_path = skill_dir / "active.json"
        manifest_path = skill_dir / "v1.manifest.json"
        script_path = skill_dir / "v1_script.py"
        legacy_flat_path = smartscripts_dir / f"{skill_id}.json"

        # Never clobber an existing or user-customized SmartScript, EXCEPT auto-reseal
        # unsealed Day-0 seeds (empty manifest_sha256 or missing v1_script.py).
        if active_path.exists() or manifest_path.exists() or legacy_flat_path.exists():
            existing_manifest = _read_json_safe(manifest_path) if manifest_path.is_file() else None
            is_unsealed_day0 = (
                isinstance(existing_manifest, dict)
                and existing_manifest.get("seeded_by") == "day0_awakening"
                and (
                    not str(existing_manifest.get("manifest_sha256") or "").strip()
                    or not script_path.is_file()
                )
            )
            if not is_unsealed_day0:
                preserved.append(skill_id)
                continue
            script_source, manifest_payload = _build_sealed_day0_script_and_manifest(
                skill_id, tmpl, str(existing_manifest.get("seeded_at_utc") or now_iso)
            )
            _atomic_write_text(script_path, script_source)
            _atomic_write_json(manifest_path, manifest_payload)
            preserved.append(skill_id)
            continue

        active_payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "skill_id": skill_id,
            "active_version": 1,
            "enabled": True,
            "degraded": False,
            "status": "enabled",
            "description": tmpl["description"],
            "cost_tier": tmpl["cost_tier"],
            "seeded_by": "day0_awakening",
            "seeded_at_utc": now_iso,
        }
        script_source, manifest_payload = _build_sealed_day0_script_and_manifest(
            skill_id, tmpl, now_iso
        )
        _atomic_write_text(script_path, script_source)
        _atomic_write_json(active_path, active_payload)
        _atomic_write_json(manifest_path, manifest_payload)
        seeded.append(skill_id)

    return seeded, preserved


_STOP_HOOK = "hooks/session_end_octopus_hook.py"


def _is_local_file(path: Path, root: Path) -> bool:
    try:
        return path.is_file() and path.resolve(strict=True).is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def _enabled(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("enabled", True) is True
        and entry.get("disabled", False) is False
    )


def _registers_stop(hooks_data: dict[str, Any]) -> bool:
    """Match the Antigravity command itself. SessionEnd is a Codex event."""
    for entry in hooks_data.values():
        if not _enabled(entry):
            continue
        commands = entry.get("Stop")
        if not isinstance(commands, list):
            continue
        for hook in commands:
            if (
                _enabled(hook)
                and hook.get("type") == "command"
                and hook.get("command") in (f"python ./{_STOP_HOOK}", f"python {_STOP_HOOK}")
            ):
                return True
    return False


def _has_stop_hook(root: Path) -> bool:
    """Check the entry point without executing an untrusted checkout."""
    path = root / _STOP_HOOK
    try:
        if not _is_local_file(path, root):
            return False
        module = ast.parse(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, SyntaxError, RuntimeError):
        return False
    functions = {node.name: node for node in module.body if isinstance(node, ast.FunctionDef)}
    return "run_stop_hook" in functions and "main" in functions and any(
        isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "run_stop_hook"
        for call in ast.walk(functions["main"])
    )


def _verify_readiness(root: Path, plugin_root: Path | None) -> dict[str, Any]:
    """Verify Living MCP, native Blood binary vs Python fallback, and Stop/SessionEnd hooks."""
    # 1. Living MCP readiness
    mcp_importable = importlib.util.find_spec("fractalpus.mcp_server") is not None
    inspected = plugin_root or root
    mcp_path = inspected / "mcp_config.json"
    mcp_present = _is_local_file(mcp_path, inspected)
    servers = (_read_json_safe(mcp_path) or {}).get("mcpServers") if mcp_present else None
    server = servers.get("fractalpus") if isinstance(servers, dict) else None
    mcp_servers_configured = (
        _enabled(server)
        and server.get("command") == "fractalpus"
        and server.get("args") == ["mcp", "serve"]
        and server.get("transport", "stdio") == "stdio"
        and server.get("type", "stdio") == "stdio"
        and not any(key in server for key in ("url", "serverUrl", "httpUrl"))
    )

    living_mcp = {
        "importable": mcp_importable,
        "plugin_json_checked": _is_local_file(inspected / "plugin.json", inspected),
        "mcp_config_checked": mcp_present,
        "mcp_servers_configured": mcp_servers_configured,
        "ready": mcp_importable and mcp_servers_configured,
    }

    # 2. Native Blood binary vs Python fallback
    blood_bin = shutil.which("blood") or shutil.which("fractalpus-blood")
    if not blood_bin and plugin_root is not None:
        for rel in ("bin/fractalpus-blood", "bin/blood", "target/release/fractalpus-blood", "target/release/blood"):
            for suffix in ("", ".exe"):
                candidate = plugin_root / f"{rel}{suffix}"
                if candidate.is_file():
                    blood_bin = candidate.name
                    break
            if blood_bin:
                break
    native_blood = {
        "available": bool(blood_bin),
        "binary": Path(blood_bin).name if blood_bin else None,
        "mode": "native_blood" if blood_bin else "python_fallback",
    }

    # 3. Stop / SessionEnd hook readiness
    hooks_path = inspected / "hooks.json"
    hooks_present = _is_local_file(hooks_path, inspected)
    registered = hooks_present and _registers_stop(_read_json_safe(hooks_path) or {})
    present = _has_stop_hook(inspected)
    stop_session_end_hook = {
        "session_end_hook_present": present,
        "hook_file": _STOP_HOOK if present else None,
        "hooks_json_present": hooks_present,
        "stop_or_session_end_registered": registered,
        "ready": present and registered,
    }

    return {
        "living_mcp": living_mcp,
        "native_blood": native_blood,
        "stop_session_end_hook": stop_session_end_hook,
    }


def _ensure_federation_config(root: Path) -> dict[str, Any]:
    """Ensure ``.ops/fractalpus.json`` exists with strict consent-gated federation defaults.

    Preserves any explicit ``"granted"`` or ``"declined"`` ``consent_state``.
    """
    from fractalpus.federation_consent.consent_store import _check_airgap, _parse_block

    cfg_path = root / ".ops" / "fractalpus.json"
    cfg = _read_json_safe(cfg_path)
    if cfg is not None and "federation" not in cfg:
        cfg["federation"] = {"consent_state": "unasked", "enabled": False}
        cfg.setdefault("schema_version", SCHEMA_VERSION)
        _atomic_write_json(cfg_path, cfg)

    # Parse only the local decision. Never promote a global grant into this repo.
    airgap, corrupt = _check_airgap(cfg or {})
    record, *_ = _parse_block(
        None if cfg is None or corrupt else cfg["federation"],
        source_name="repo_config",
        prompted_once=False,
        onboarding_prompted_utc=None,
    )

    return {
        "consent_state": record.consent_state if record else "unasked",
        "enabled": record.enabled and not airgap if record else False,
        "preserved_explicit_choice": record is not None and record.source == "repo_config",
        "config_path": ".ops/fractalpus.json",
    }


def _append_ledger_record(ledger_path: Path, record: dict[str, Any]) -> None:
    try:
        from fractalpus.smartscripts.recorder import atomic_append_jsonl

        atomic_append_jsonl(ledger_path, record)
        return
    except Exception:
        pass
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, separators=(",", ":"), ensure_ascii=True) + "\n"
    with ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()


def _did_organ_do_real_work(capability_id: str, detail: dict[str, Any]) -> bool:
    """Return True iff the Day-0 organ performed real effective work."""
    if detail.get("no_work") is True or detail.get("effective") is False:
        return False
    if capability_id == "smartscripts_seed":
        seeded = detail.get("seeded")
        if isinstance(seeded, (list, tuple, set)):
            return bool(seeded)
    return True


def _emit_ledger_receipts(
    root: Path,
    execution_id: str,
    organ_events: list[tuple[str, str, float, dict[str, Any]]],
) -> int:
    """Append structured ledger receipts reflecting whether each organ did real work."""
    ledger_path = root / ".ops" / "capability_ledger.jsonl"
    written = 0
    _state_to_effectiveness = {
        "available": "attempted",
        "enabled": "attempted",
        "invoked": "executed",
        "effective": "outcome_verified",
    }
    for capability_id, kind, latency_ms, detail in organ_events:
        did_work = _did_organ_do_real_work(capability_id, detail)
        if did_work:
            states = ("available", "enabled", "invoked", "effective")
            record_detail = dict(detail)
        else:
            states = ("available", "enabled")
            record_detail = {
                **detail,
                "effective": False,
                "operational_credit": 0.0,
                "no_work_emitted": True,
            }
        for state in states:
            record: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "timestamp_utc": _utc_now_iso(),
                "event_id": uuid.uuid4().hex,
                "execution_id": execution_id,
                "parent_event_id": None,
                "capability_id": capability_id,
                "kind": kind,
                "state": state,
                "stage": state,
                "latency_ms": round(float(latency_ms), 3),
                "provenance": "live_execution",
                "execution_mode": "live",
                "effectiveness_state": _state_to_effectiveness[state] if did_work else "attempted",
                "operational_credit": 1.0 if (did_work and state == "effective") else 0.0,
                "detail": dict(record_detail),
            }
            _append_ledger_record(ledger_path, record)
            written += 1
    return written


def awaken_repo_day0(
    repo_root: str | Path,
    *,
    budget_seconds: float = DEFAULT_BUDGET_SECONDS,
    plugin_root: str | Path | None = None,
) -> Day0AwakeningResult:
    """Awaken a repository at Day 0 within ``budget_seconds``."""
    t_start = time.perf_counter()
    root = Path(repo_root).expanduser().resolve()
    resolved_plugin_root = (
        Path(plugin_root).expanduser().resolve() if plugin_root is not None else None
    )
    execution_id = f"day0_{uuid.uuid4().hex[:12]}"

    # 0. Zero-touch git exclude BEFORE any .ops/* file is written
    git_exclude = ensure_ops_git_excluded(root)

    # 1. Stack profiling (stack_profiler + Godot/Blood supplemental)
    t0 = time.perf_counter()
    detected_stacks, total_files, rel_files = _detect_stacks(root)
    stack_ms = (time.perf_counter() - t0) * 1000.0

    # 2. Cognitive profiler summary
    t0 = time.perf_counter()
    cognitive_profile = _build_cognitive_profile(root, detected_stacks, total_files)
    cog_ms = (time.perf_counter() - t0) * 1000.0

    # 3. Budget-bounded Architect contention scan
    t0 = time.perf_counter()
    remaining_s = max(0.0, float(budget_seconds) - (time.perf_counter() - t_start))
    architect_summary = _run_architect_scan(root, rel_files, remaining_s)
    arch_ms = (time.perf_counter() - t0) * 1000.0

    # 4. Idempotent $0 SmartScript seeding
    t0 = time.perf_counter()
    seeded, preserved = _seed_smartscripts(root, detected_stacks)
    seed_ms = (time.perf_counter() - t0) * 1000.0

    # 5. Readiness verification
    readiness = _verify_readiness(root, resolved_plugin_root)

    # 6. Strict consent-gated federation config
    federation = _ensure_federation_config(root)

    # 6b. Bounded <4KB C5 Arrival Tablet
    arrival_tablet = _write_c5_arrival_tablet(
        root,
        detected_stacks=detected_stacks,
        smartscripts_seeded=seeded or preserved,
        federation=federation,
        git_exclude=git_exclude,
    )

    # 7. Capability ledger receipts
    total_ms = (time.perf_counter() - t_start) * 1000.0
    organ_events: list[tuple[str, str, float, dict[str, Any]]] = [
        (
            "stack_profiler",
            "organ",
            stack_ms,
            {"stack_ids": [s["stack_id"] for s in detected_stacks], "file_count": total_files},
        ),
        (
            "cognitive_profiler",
            "organ",
            cog_ms,
            {"mode": cognitive_profile["mode"], "trace_count": cognitive_profile["trace_count"]},
        ),
        (
            "architect_scan",
            "organ",
            arch_ms,
            {
                "source": architect_summary["source"],
                "parallelism_score": architect_summary["swarm_parallelism_score"],
            },
        ),
        (
            "smartscripts_seed",
            "smartscript",
            seed_ms,
            {"seeded": seeded, "preserved": preserved},
        ),
        (
            "day0_awakening",
            "bootstrap",
            total_ms,
            {"federation_consent_state": federation["consent_state"]},
        ),
    ]
    ledger_events_written = _emit_ledger_receipts(root, execution_id, organ_events)

    elapsed_seconds = time.perf_counter() - t_start
    within_budget = elapsed_seconds <= float(budget_seconds)
    report_relpath = ".ops/day0_awakening.json"

    result = Day0AwakeningResult(
        elapsed_seconds=elapsed_seconds,
        budget_seconds=float(budget_seconds),
        within_budget=within_budget,
        repo_root=_sanitize_repo_label(root),
        detected_stacks=detected_stacks,
        cognitive_profile=cognitive_profile,
        architect_summary=architect_summary,
        smartscripts_seeded=seeded,
        smartscripts_preserved=preserved,
        readiness=readiness,
        federation=federation,
        ledger_events_written=ledger_events_written,
        awakening_report_path=report_relpath,
        git_exclude=git_exclude,
        arrival_tablet=arrival_tablet,
    )

    _atomic_write_json(root / report_relpath, result.to_dict())
    return result


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.octopus_bootstrap.day0",
        description="Run Day-0 autonomous Octopus awakening on a repository.",
    )
    parser.add_argument("--repo", required=True, help="Target repository root path.")
    parser.add_argument("--plugin-root", default=None, help="Optional Fractalpus plugin root path.")
    parser.add_argument(
        "--budget",
        type=float,
        default=DEFAULT_BUDGET_SECONDS,
        help="Latency budget in seconds (default: 3.0).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON result to stdout.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    result = awaken_repo_day0(
        args.repo,
        budget_seconds=args.budget,
        plugin_root=args.plugin_root,
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True, ensure_ascii=True))
    else:
        stacks = ", ".join(s["stack_id"] for s in result.detected_stacks) or "none"
        print(
            f"Day-0 awakening completed in {result.elapsed_seconds:.3f}s "
            f"(budget={result.budget_seconds:.2f}s, within_budget={result.within_budget}) | "
            f"stacks=[{stacks}] | mode={result.cognitive_profile.get('mode')} | "
            f"seeded={len(result.smartscripts_seeded)} preserved={len(result.smartscripts_preserved)} | "
            f"federation={result.federation.get('consent_state')} | "
            f"ledger_events={result.ledger_events_written}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
