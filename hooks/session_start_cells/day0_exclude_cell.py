"""Turn-0 zero-touch Day-0 awakening, ``<git_common_dir>/info/exclude`` guard,
``<4KB`` C5 Arrival Tablet, and Session-2 inherited SmartScript/scar surfacing.

Pure Python 3.10+ stdlib only. Zero top-level ``fractalpus.*`` imports.
Safe under ``python -I -S -B`` with zero ``PYTHONPATH``.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any
import uuid

SCHEMA_VERSION = "1.0"
DAY0_AUTO_BUDGET_SECONDS = 2.5
ARRIVAL_TABLET_MAX_BYTES = 4096
_EXCLUDE_COMMENT = "# Fractalpus local runtime state (zero-touch)"
_EXCLUDE_ENTRY = ".ops/"

_SKIP_DIRS: frozenset[str] = frozenset(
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

_SMARTSCRIPT_TEMPLATES: dict[str, dict[str, Any]] = {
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
    "godot": ("godot-headless-check",),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n")


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None


def resolve_git_common_dir(repo_root: Path) -> Path | None:
    """Resolve the git common directory for both standard repos and linked worktrees.

    - Standard repo: ``<repo_root>/.git`` is a directory -> returns it.
    - Linked worktree: ``<repo_root>/.git`` is a file containing ``gitdir: <path>``.
      Follows ``<gitdir>/commondir`` when present (resolving relative paths against
      ``<gitdir>``).
    """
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


def ensure_ops_git_excluded(repo_root: Path) -> dict[str, Any]:
    """Idempotently add ``.ops/`` to ``<git_common_dir>/info/exclude``.

    Must be called BEFORE any ``.ops/*`` file is written so ``git status --porcelain``
    stays 100% clean even when the repository's ``.gitignore`` does not list ``.ops/``.
    """
    common_dir = resolve_git_common_dir(repo_root)
    if common_dir is None:
        return {
            "ok": False,
            "excluded": False,
            "already_present": False,
            "added": False,
            "exclude_path": None,
            "reason": "not_a_git_repo",
        }

    exclude_path = common_dir / "info" / "exclude"
    try:
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        existing_text = exclude_path.read_text(encoding="utf-8-sig", errors="replace") if exclude_path.is_file() else ""
        for line in existing_text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped in (".ops/", ".ops", "/.ops/", "/.ops"):
                return {
                    "ok": True,
                    "excluded": True,
                    "already_present": True,
                    "added": False,
                    "exclude_path": str(exclude_path),
                    "reason": "already_excluded",
                }

        prefix = ""
        if existing_text and not existing_text.endswith("\n"):
            prefix = "\n"
        addition = f"{prefix}{_EXCLUDE_COMMENT}\n{_EXCLUDE_ENTRY}\n"
        with exclude_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(addition)
            fh.flush()
        return {
            "ok": True,
            "excluded": True,
            "already_present": False,
            "added": True,
            "exclude_path": str(exclude_path),
            "reason": "added",
        }
    except OSError as exc:
        return {
            "ok": False,
            "excluded": False,
            "already_present": False,
            "added": False,
            "exclude_path": str(exclude_path),
            "reason": f"os_error:{exc}",
        }


def _quick_detect_stacks(root: Path, *, max_files: int = 2500) -> tuple[list[dict[str, Any]], int]:
    rel_files: list[str] = []
    ext_counts: dict[str, int] = {}
    by_name: dict[str, list[str]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _SKIP_DIRS and not d.endswith(".egg-info")
        )
        rel_dir = os.path.relpath(dirpath, root)
        prefix = "" if rel_dir == "." else rel_dir.replace("\\", "/") + "/"
        for fname in sorted(filenames):
            rel = f"{prefix}{fname}"
            rel_files.append(rel)
            by_name.setdefault(fname.lower(), []).append(rel)
            _, ext = os.path.splitext(fname)
            if ext:
                el = ext.lower()
                ext_counts[el] = ext_counts.get(el, 0) + 1
            if len(rel_files) >= max_files:
                break
        if len(rel_files) >= max_files:
            break

    def _ext_samples(ext: str) -> list[str]:
        return [p for p in rel_files if p.lower().endswith(ext)][:3]

    detected: list[dict[str, Any]] = []

    def _add(stack_id: str, display: str, conf: float, evidence: list[str]) -> None:
        if not evidence:
            return
        detected.append(
            {
                "stack_id": stack_id,
                "display_name": display,
                "confidence": conf,
                "evidence_files": evidence[:5],
                "source": "day0_stdlib_detector",
            }
        )

    py_manifests = by_name.get("pyproject.toml", []) + by_name.get("setup.py", []) + by_name.get("requirements.txt", [])
    if py_manifests or ext_counts.get(".py", 0) > 0:
        _add("python", "Python", 0.96 if py_manifests else 0.72, py_manifests[:3] or _ext_samples(".py"))

    ts_manifests = by_name.get("tsconfig.json", []) + by_name.get("package.json", [])
    if ts_manifests or (ext_counts.get(".ts", 0) + ext_counts.get(".tsx", 0) + ext_counts.get(".js", 0)) > 0:
        _add(
            "typescript",
            "TypeScript",
            0.95 if by_name.get("tsconfig.json") else 0.75,
            ts_manifests[:3] or _ext_samples(".ts") or _ext_samples(".tsx") or _ext_samples(".js"),
        )

    cargo_tomls = by_name.get("cargo.toml", [])
    if cargo_tomls or ext_counts.get(".rs", 0) > 0:
        _add("rust", "Rust", 0.97 if cargo_tomls else 0.72, cargo_tomls[:3] or _ext_samples(".rs"))

    godot_proj = by_name.get("project.godot", [])
    if godot_proj or ext_counts.get(".gd", 0) > 0:
        _add("godot", "Godot", 0.98 if godot_proj else 0.75, godot_proj[:3] or _ext_samples(".gd"))

    blood_tomls = by_name.get("blood.toml", [])
    if blood_tomls or ext_counts.get(".blood", 0) > 0:
        _add("blood", "Blood", 0.98 if blood_tomls else 0.78, blood_tomls[:3] or _ext_samples(".blood"))

    gomods = by_name.get("go.mod", [])
    if gomods or ext_counts.get(".go", 0) > 0:
        _add("go", "Go", 0.97 if gomods else 0.72, gomods[:3] or _ext_samples(".go"))

    return detected, len(rel_files)


def _seed_smartscripts_stdlib(
    root: Path,
    detected_stacks: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    smartscripts_dir = root / ".ops" / "smartscripts"
    smartscripts_dir.mkdir(parents=True, exist_ok=True)
    selected: list[str] = ["pulse", "pre-pr-verify"]
    stack_ids = {str(s.get("stack_id", "")).lower() for s in detected_stacks}
    for sid in ("python", "rust", "typescript", "godot"):
        if sid in stack_ids:
            for script_id in _STACK_TO_SCRIPTS.get(sid, ()):
                if script_id not in selected:
                    selected.append(script_id)

    seeded: list[str] = []
    preserved: list[str] = []
    now_iso = _utc_now_iso()
    for skill_id in selected:
        tmpl = _SMARTSCRIPT_TEMPLATES[skill_id]
        skill_dir = smartscripts_dir / skill_id
        active_path = skill_dir / "active.json"
        manifest_path = skill_dir / "v1.manifest.json"
        legacy_flat_path = smartscripts_dir / f"{skill_id}.json"
        if active_path.exists() or manifest_path.exists() or legacy_flat_path.exists():
            preserved.append(skill_id)
            continue
        _atomic_write_json(
            active_path,
            {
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
            },
        )
        _atomic_write_json(
            manifest_path,
            {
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
                "steps": [{"kind": "shell", "command": tmpl["command"]}],
                "tags": list(tmpl["tags"]),
                "seeded_by": "day0_awakening",
                "seeded_at_utc": now_iso,
            },
        )
        seeded.append(skill_id)
    return seeded, preserved


def _ensure_federation_unasked_stdlib(root: Path) -> dict[str, Any]:
    cfg_path = root / ".ops" / "fractalpus.json"
    cfg = _read_json_safe(cfg_path)
    if cfg is not None and "federation" not in cfg:
        cfg["federation"] = {"consent_state": "unasked", "enabled": False}
        cfg.setdefault("schema_version", SCHEMA_VERSION)
        _atomic_write_json(cfg_path, cfg)
    fed = (cfg or {}).get("federation") if isinstance(cfg, dict) else None
    if not isinstance(fed, dict):
        return {"consent_state": "unasked", "enabled": False, "config_path": ".ops/fractalpus.json"}
    consent_state = str(fed.get("consent_state") or "unasked")
    enabled = bool(fed.get("enabled") is True and consent_state == "granted")
    return {
        "consent_state": consent_state,
        "enabled": enabled,
        "config_path": ".ops/fractalpus.json",
    }


def write_c5_arrival_tablet(
    root: Path,
    *,
    detected_stacks: list[dict[str, Any]],
    smartscripts_seeded: list[str],
    federation: dict[str, Any],
    exclude_result: dict[str, Any],
) -> dict[str, Any]:
    """Write a bounded ``<4KB`` C5 Arrival Tablet to ``.ops/arrival_tablet.md``."""
    stacks_str = ", ".join(str(s.get("stack_id", "")) for s in detected_stacks) or "generic"
    scripts_str = ", ".join(smartscripts_seeded) or "none"
    consent_state = str(federation.get("consent_state", "unasked"))
    excluded = bool(exclude_result.get("excluded"))
    lines = [
        "# C5 Arrival Tablet (Zero-Touch Day-0)",
        f"- **Repo:** `{root.name or '.'}`",
        f"- **Stacks:** {stacks_str}",
        f"- **3-Gear SmartScripts:** {scripts_str}",
        f"- **Federation:** `consent_state={consent_state}`, `enabled={bool(federation.get('enabled'))}`",
        f"- **Git Hygiene:** `.ops/` excluded via `<git_common_dir>/info/exclude` (`excluded={excluded}`)",
    ]
    text = "\n".join(lines) + "\n"
    raw = text.encode("utf-8")
    if len(raw) >= ARRIVAL_TABLET_MAX_BYTES:
        text = raw[: ARRIVAL_TABLET_MAX_BYTES - 16].decode("utf-8", errors="ignore").rstrip() + "\n"
        raw = text.encode("utf-8")
    tablet_path = root / ".ops" / "arrival_tablet.md"
    _atomic_write_text(tablet_path, text)
    return {
        "path": ".ops/arrival_tablet.md",
        "bytes": len(raw),
        "within_4kb": len(raw) < ARRIVAL_TABLET_MAX_BYTES,
    }


def auto_awaken_repo_day0_stdlib(
    repo_root: Path,
    *,
    budget_seconds: float = DAY0_AUTO_BUDGET_SECONDS,
) -> dict[str, Any]:
    """Turn-0 Zero-Touch Day-0 auto-awakening in pure stdlib.

    Idempotently excludes ``.ops/`` via ``<git_common_dir>/info/exclude`` BEFORE
    writing any ``.ops/*`` file, profiles stacks in ``<2.5s``, writes ``<4KB``
    C5 Arrival Tablet, seeds ``$0`` SmartScripts, and preserves
    ``federation.consent_state == "unasked"``.
    """
    t0 = time.perf_counter()
    root = Path(repo_root).expanduser().resolve()
    awakening_file = root / ".ops" / "day0_awakening.json"
    if awakening_file.is_file():
        return {
            "already_awakened": True,
            "awakened_now": False,
            "awakening_report_path": ".ops/day0_awakening.json",
        }

    common_dir = resolve_git_common_dir(root)
    if common_dir is None:
        return {
            "already_awakened": False,
            "awakened_now": False,
            "skipped_reason": "not_a_git_repo",
        }

    if not os.access(str(root), os.W_OK):
        return {
            "already_awakened": False,
            "awakened_now": False,
            "skipped_reason": "repo_not_writable",
        }

    exclude_result = ensure_ops_git_excluded(root)
    detected_stacks, total_files = _quick_detect_stacks(root)
    seeded, preserved = _seed_smartscripts_stdlib(root, detected_stacks)
    federation = _ensure_federation_unasked_stdlib(root)
    tablet_info = write_c5_arrival_tablet(
        root,
        detected_stacks=detected_stacks,
        smartscripts_seeded=seeded or preserved,
        federation=federation,
        exclude_result=exclude_result,
    )

    elapsed_seconds = time.perf_counter() - t0
    within_budget = elapsed_seconds <= float(budget_seconds)
    execution_id = f"day0_auto_{uuid.uuid4().hex[:10]}"

    # Emit minimal capability ledger receipts
    ledger_path = root / ".ops" / "capability_ledger.jsonl"
    now_iso = _utc_now_iso()
    ledger_lines = []
    for state in ("available", "enabled", "invoked", "effective"):
        ledger_lines.append(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "timestamp_utc": now_iso,
                    "event_id": uuid.uuid4().hex,
                    "execution_id": execution_id,
                    "parent_event_id": None,
                    "capability_id": "day0_auto_awakening",
                    "kind": "bootstrap",
                    "state": state,
                    "stage": state,
                    "latency_ms": round(elapsed_seconds * 1000.0, 3),
                    "provenance": "live_execution",
                    "detail": {
                        "stacks": [s["stack_id"] for s in detected_stacks],
                        "seeded": seeded,
                        "federation_consent_state": federation["consent_state"],
                    },
                },
                separators=(",", ":"),
                ensure_ascii=True,
            )
            + "\n"
        )
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.writelines(ledger_lines)
        fh.flush()

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "elapsed_seconds": round(elapsed_seconds, 4),
        "budget_seconds": float(budget_seconds),
        "within_budget": within_budget,
        "repo_root": root.name or ".",
        "detected_stacks": detected_stacks,
        "cognitive_profile": {
            "mode": "swarm_ready" if (total_files >= 50 or len(detected_stacks) >= 2) else "solo",
            "file_count": total_files,
            "stack_count": len(detected_stacks),
        },
        "smartscripts_seeded": seeded,
        "smartscripts_preserved": preserved,
        "federation": federation,
        "git_exclude": exclude_result,
        "arrival_tablet": tablet_info,
        "ledger_events_written": len(ledger_lines),
        "awakening_report_path": ".ops/day0_awakening.json",
    }
    _atomic_write_json(awakening_file, report)
    report["already_awakened"] = False
    report["awakened_now"] = True
    return report


def build_turn1_arrival_block(awakening: dict[str, Any]) -> str:
    """Render a concise Turn-1 Arrival Block when Day-0 auto-awakening ran on Session 1."""
    if not awakening.get("awakened_now"):
        return ""
    stacks = ", ".join(str(s.get("stack_id", "")) for s in (awakening.get("detected_stacks") or [])) or "generic"
    seeded = ", ".join(awakening.get("smartscripts_seeded") or []) or "none"
    fed = awakening.get("federation") or {}
    consent = str(fed.get("consent_state", "unasked"))
    elapsed = awakening.get("elapsed_seconds", 0.0)
    tablet_bytes = int((awakening.get("arrival_tablet") or {}).get("bytes", 0))
    return (
        "[Turn-1 Day-0 Arrival] Zero-touch awakening complete "
        f"({elapsed:.3f}s, stacks=[{stacks}], 3-Gear SmartScripts=[{seeded}], "
        f"tablet={tablet_bytes}B, federation={consent}, git-clean=.ops/ excluded)."
    )


def build_session2_inherited_context(repo_root: Path) -> str:
    """Surface repo-minted SmartScripts and compiled scars on Session 2+."""
    ops_dir = Path(repo_root) / ".ops"
    if not ops_dir.is_dir():
        return ""

    promoted_scripts: list[str] = []
    ss_dir = ops_dir / "smartscripts"
    if ss_dir.is_dir():
        for entry in sorted(ss_dir.iterdir()):
            if entry.is_dir():
                active = _read_json_safe(entry / "active.json")
                if isinstance(active, dict) and active.get("organ") == "session_end_octopus_hook":
                    cmd = str(active.get("command") or active.get("description") or "").strip()
                    promoted_scripts.append(f"{entry.name} (`{cmd}`)" if cmd else entry.name)
            elif entry.is_file() and entry.suffix == ".json":
                doc = _read_json_safe(entry)
                if isinstance(doc, dict) and doc.get("organ") == "session_end_octopus_hook":
                    slug = str(doc.get("slug") or entry.stem)
                    if not any(s.startswith(f"{slug} ") or s == slug for s in promoted_scripts):
                        cmd = str(doc.get("command") or doc.get("pattern") or "").strip()
                        promoted_scripts.append(f"{slug} (`{cmd}`)" if cmd else slug)

    scars: list[str] = []
    graveyard = ops_dir / "graveyard.jsonl"
    if graveyard.is_file():
        try:
            with graveyard.open("rb") as _gfh:
                _gsize = graveyard.stat().st_size
                if _gsize > 16384:
                    _gfh.seek(_gsize - 16384)
                    _gfh.readline()
                _gtext = _gfh.read().decode("utf-8-sig", errors="replace")
            for line in _gtext.splitlines()[-8:]:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if isinstance(rec, dict):
                    summary = str(rec.get("summary") or "").strip()
                    if summary:
                        scars.append(summary[:120])
        except (OSError, ValueError):
            pass

    if not promoted_scripts and not scars:
        return ""

    parts: list[str] = ["[Inherited Repo Memory]"]
    if promoted_scripts:
        parts.append("Promoted 3-Gear SmartScripts: " + ", ".join(promoted_scripts[:5]))
    if scars:
        parts.append("Compiled Scars: " + " | ".join(scars[:3]))
    return " ".join(parts)
