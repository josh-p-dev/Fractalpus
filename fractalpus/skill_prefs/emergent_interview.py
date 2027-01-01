"""Emergent adaptive preference-gathering and execution-spec generator for Fractalpus skills."""

from __future__ import annotations

import importlib.metadata
import json
import math
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.feedback.collector import collect_runtime_metadata
from fractalpus.feedback.redactor import CONSENT_PHRASE, verify_redacted
from fractalpus.skill_prefs.preference_learner import (
    get_learned_preferences,
    resolve_canonical_skill_name,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_RECOMMENDED_PREFIX = "(Recommended) "
_SMARTSCRIPT_SUFFIXES = {".json", ".yaml", ".yml", ".py"}
_MAX_SCAR_TITLES = 12
_ONBOARDING_SKILLS = {"init-org", "init", "fractalpus", "setup"}
_WORKSPACE_SUBDIRS = (
    "crates",
    "packages",
    "apps",
    "services",
    "fractalpus-native",
    "src",
    "libs",
    "native",
    "tools",
    "scripts",
    "plugins",
    "modules",
    "cmd",
    "pkg",
)
_CAPABILITY_LEDGER_TAIL_BYTES = 256 * 1024
_FAILED_OUTCOMES = {"failed", "fail", "error", "ineffective", "timeout", "blocked"}


def _strip_recommended(value: str) -> str:
    text = value.strip()
    if text.startswith(_RECOMMENDED_PREFIX):
        return text[len(_RECOMMENDED_PREFIX) :].strip()
    return text


def _normalize_skill_name(skill_name: str) -> str:
    cleaned = skill_name.strip().lower().lstrip("/")
    if cleaned in {"model-gearing", "model_gearing"}:
        return "model-gearing"
    return cleaned


def _detect_languages(repo_root: Path) -> list[str]:
    languages: list[str] = []
    root_markers: list[tuple[str, str]] = [
        ("pyproject.toml", "Python"),
        ("setup.py", "Python"),
        ("Cargo.toml", "Rust"),
        ("package.json", "Node/TypeScript"),
        ("tsconfig.json", "Node/TypeScript"),
        ("go.mod", "Go"),
        ("Makefile", "C/Make"),
    ]
    workspace_markers: list[tuple[str, str]] = [
        ("Cargo.toml", "Rust"),
        ("pyproject.toml", "Python"),
        ("package.json", "Node/TypeScript"),
        ("tsconfig.json", "Node/TypeScript"),
        ("go.mod", "Go"),
    ]

    for filename, lang in root_markers:
        if (repo_root / filename).exists() and lang not in languages:
            languages.append(lang)

    blood_found = any(repo_root.glob("*.blood"))

    scan_dirs: list[Path] = []
    for subdir_name in _WORKSPACE_SUBDIRS:
        ws_dir = repo_root / subdir_name
        if not ws_dir.is_dir():
            continue
        scan_dirs.append(ws_dir)
        try:
            for child in ws_dir.iterdir():
                if child.is_dir() and not child.name.startswith("."):
                    scan_dirs.append(child)
        except OSError:
            continue

    for directory in scan_dirs:
        for filename, lang in workspace_markers:
            if lang not in languages and (directory / filename).exists():
                languages.append(lang)
        if not blood_found and any(directory.glob("*.blood")):
            blood_found = True

    if not blood_found and (repo_root / "src").is_dir():
        blood_found = any((repo_root / "src").rglob("*.blood"))

    if blood_found and "Blood" not in languages:
        languages.append("Blood")

    return languages


def _detect_fractalpus_version(repo_root: Path) -> str:
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8", errors="replace")
            match = re.search(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']', text)
            if match:
                return match.group(1).strip()
        except OSError:
            pass

    try:
        from fractalpus import __version__

        if isinstance(__version__, str) and __version__.strip():
            return __version__.strip()
    except (ImportError, AttributeError):
        return _metadata_version()

    return _metadata_version()


def _metadata_version() -> str:
    try:
        return importlib.metadata.version("fractalpus")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _extract_scar_title(item: Any) -> str:
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        for key in ("title", "name", "summary", "scar", "slug", "id"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _extract_scars_from_json(path: Path) -> tuple[int, list[str]]:
    if not path.is_file():
        return 0, []
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return 0, []

    items: list[Any] = []
    explicit_count = 0
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for count_key in ("count", "total", "total_scars"):
            raw_count = data.get(count_key)
            if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count > explicit_count:
                explicit_count = raw_count
        for list_key in ("scars", "items", "entries", "triaged", "records"):
            raw_list = data.get(list_key)
            if isinstance(raw_list, list):
                items = raw_list
                break
        if not items and not explicit_count:
            # Mapping of scar_id -> scar dict/str
            for k, v in data.items():
                if isinstance(v, (dict, str)):
                    items.append(v if _extract_scar_title(v) else str(k))

    titles: list[str] = []
    for item in items:
        if len(titles) >= _MAX_SCAR_TITLES:
            break
        title = _extract_scar_title(item)
        if title and title not in titles:
            titles.append(title)

    return max(explicit_count, len(items)), titles


def _scan_scars(ops_dir: Path) -> tuple[int, list[str]]:
    count = 0
    titles: list[str] = []

    scars_dir = ops_dir / "scars"
    if scars_dir.is_dir():
        for entry in sorted(scars_dir.iterdir()):
            if not entry.is_file():
                continue
            count += 1
            if len(titles) < _MAX_SCAR_TITLES:
                titles.append(entry.stem.replace("_", " ").replace("-", " ").strip())

    scars_md = ops_dir / "SCARS.md"
    if scars_md.is_file():
        try:
            text = scars_md.read_text(encoding="utf-8", errors="replace")
            headings = re.findall(r"(?m)^#{2,3}\s+(.+?)\s*$", text)
            if headings:
                count = max(count, len(headings)) if count else len(headings)
                for h in headings:
                    if len(titles) >= _MAX_SCAR_TITLES:
                        break
                    cleaned = h.strip()
                    if cleaned and cleaned not in titles:
                        titles.append(cleaned)
        except OSError:
            pass

    for json_path in (
        ops_dir / "rsi" / "scars_triaged_latest.json",
        ops_dir / "rsi" / "astra_witness_scars.json",
        ops_dir / "graveyard_scars_index.json",
    ):
        json_count, json_titles = _extract_scars_from_json(json_path)
        if json_count:
            count = max(count, json_count) if count else json_count
        for t in json_titles:
            if len(titles) >= _MAX_SCAR_TITLES:
                break
            if t not in titles:
                titles.append(t)

    return count, titles


def _count_capability_ledger_friction(ledger_path: Path) -> int:
    if not ledger_path.is_file():
        return 0
    try:
        size = ledger_path.stat().st_size
        with ledger_path.open("rb") as fh:
            if size > _CAPABILITY_LEDGER_TAIL_BYTES:
                fh.seek(size - _CAPABILITY_LEDGER_TAIL_BYTES)
                raw = fh.read()
                # Drop potentially truncated first line
                nl = raw.find(b"\n")
                raw = raw[nl + 1 :] if nl != -1 else b""
            else:
                raw = fh.read()
    except OSError:
        return 0

    count = 0
    for line in raw.decode("utf-8", errors="replace").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            entry = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        if (
            entry.get("ok") is False
            or entry.get("success") is False
            or entry.get("effective") is False
            or entry.get("failed") is True
            or str(entry.get("status", "")).strip().lower() in _FAILED_OUTCOMES
            or str(entry.get("outcome", "")).strip().lower() in _FAILED_OUTCOMES
        ):
            count += 1
    return count


def _count_friction_events(ops_dir: Path) -> int:
    total = 0
    if not ops_dir.is_dir():
        return 0
    seen: set[Path] = set()
    for pattern in ("friction*.jsonl", "hook_events*.jsonl", "hook_watchdog_events.jsonl"):
        for path in sorted(ops_dir.glob(pattern)):
            if not path.is_file() or path in seen:
                continue
            seen.add(path)
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    total += sum(1 for line in fh if line.strip())
            except OSError:
                continue

    total += _count_capability_ledger_friction(ops_dir / "capability_ledger.jsonl")
    return total


def _count_smartscripts(repo_root: Path, ops_dir: Path) -> int:
    file_total = 0
    registry_total = 0
    for directory in (repo_root / "smartscripts", ops_dir / "smartscripts"):
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            if entry.is_file():
                if entry.name == "registry.json":
                    try:
                        data = json.loads(entry.read_text(encoding="utf-8", errors="replace"))
                        if isinstance(data, list):
                            registry_total += len(data)
                        elif isinstance(data, dict):
                            for key in ("scripts", "smartscripts", "entries", "items"):
                                if isinstance(data.get(key), list):
                                    registry_total += len(data[key])
                                    break
                            else:
                                registry_total += len(data)
                    except (OSError, json.JSONDecodeError):
                        pass
                elif entry.suffix.lower() in _SMARTSCRIPT_SUFFIXES:
                    file_total += 1
            elif entry.is_dir() and not entry.name.startswith("."):
                try:
                    if any(
                        sub.is_file() and sub.suffix.lower() in _SMARTSCRIPT_SUFFIXES
                        for sub in entry.iterdir()
                    ):
                        file_total += 1
                except OSError:
                    continue
    return max(file_total, registry_total)


def _count_shift_handoffs(ops_dir: Path) -> int:
    if not ops_dir.is_dir():
        return 0
    total = sum(1 for p in ops_dir.glob("*HANDOFF*") if p.is_file())
    handoffs_dir = ops_dir / "handoffs"
    if handoffs_dir.is_dir():
        try:
            total += sum(1 for p in handoffs_dir.iterdir() if p.is_file())
        except OSError:
            pass
    return total


def _read_config_defaults(repo_root: Path, ops_dir: Path) -> tuple[str, str]:
    active_gear = "standard"
    autonomy_profile = "balanced"
    for cfg_path in (ops_dir / "fractalpus.json", repo_root / "fractalpus.config.json"):
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        gear = data.get("active_gear") or data.get("gear")
        if isinstance(gear, str) and gear.strip():
            active_gear = gear.strip()
        profile = data.get("autonomy_profile") or data.get("autonomy")
        if isinstance(profile, str) and profile.strip():
            autonomy_profile = profile.strip()
        elif isinstance(profile, dict):
            nested = profile.get("profile") or profile.get("mode")
            if isinstance(nested, str) and nested.strip():
                autonomy_profile = nested.strip()
        break
    return active_gear, autonomy_profile


def _detect_env_key_configured(repo_root: Path, key_name: str) -> bool:
    """Return True if key_name is non-empty in environment or repo .env without exposing values."""
    if os.environ.get(key_name, "").strip():
        return True

    env_path = repo_root / ".env"
    if not env_path.is_file():
        return False

    try:
        for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            if "=" not in line:
                continue
            name, value = line.split("=", 1)
            if name.strip() == key_name:
                cleaned = value.strip().strip("'\"")
                if cleaned:
                    return True
    except OSError:
        return False

    return False


def _read_git_head_direct(repo_root: Path) -> tuple[bool, str, int]:
    """Read .git/HEAD (and reflog count if available) without spawning git."""
    dot_git = repo_root / ".git"
    if not dot_git.exists():
        return False, "unknown", 0
    git_dir = dot_git
    if dot_git.is_file():
        try:
            content = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if content.startswith("gitdir:"):
                raw_dir = content[len("gitdir:") :].strip()
                git_dir = (repo_root / raw_dir).resolve()
        except OSError:
            return False, "unknown", 0
    head_path = git_dir / "HEAD"
    if not head_path.is_file():
        return False, "unknown", 0
    try:
        head_text = head_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False, "unknown", 0
    if not head_text:
        return False, "unknown", 0
    if head_text.startswith("ref: "):
        ref = head_text[len("ref: ") :].strip()
        if ref.startswith("refs/heads/"):
            branch = ref[len("refs/heads/") :]
        else:
            branch = ref
    else:
        branch = head_text[:12]

    reflog_count = 0
    reflog_path = git_dir / "logs" / "HEAD"
    if reflog_path.is_file():
        try:
            with reflog_path.open("r", encoding="utf-8", errors="replace") as fh:
                reflog_count = sum(1 for line in fh if line.strip())
        except OSError:
            reflog_count = 0
    return True, branch, reflog_count


def _inspect_git(repo_root: Path) -> tuple[int, str, bool, list[str]]:
    recent_commit_count = 0
    active_branch = "unknown"
    has_remote = False
    hot_modules: list[str] = []
    kw = windows_silent_subprocess_kwargs()

    is_git_repo, direct_branch, direct_reflog_count = _read_git_head_direct(repo_root)
    if is_git_repo and direct_branch != "unknown":
        active_branch = direct_branch

    if not is_git_repo:
        try:
            status_res = subprocess.run(
                ["git", "-C", str(repo_root), "status", "--porcelain=v2", "--branch"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **kw,
            )
            if status_res.returncode == 0:
                is_git_repo = True
                for line in status_res.stdout.splitlines():
                    if line.startswith("# branch.head "):
                        branch_val = line[len("# branch.head ") :].strip()
                        if branch_val:
                            active_branch = branch_val
                    elif line.startswith("# branch.upstream ") and line[len("# branch.upstream ") :].strip():
                        has_remote = True
        except (OSError, subprocess.SubprocessError):
            pass

    if not is_git_repo:
        return recent_commit_count, active_branch, has_remote, hot_modules

    if not has_remote:
        try:
            remote_res = subprocess.run(
                ["git", "-C", str(repo_root), "remote"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **kw,
            )
            if remote_res.returncode == 0 and remote_res.stdout.strip():
                has_remote = True
        except (OSError, subprocess.SubprocessError):
            pass

    try:
        log_res = subprocess.run(
            ["git", "-C", str(repo_root), "log", "-n", "12", "--name-only", "--format====%h|%s"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **kw,
        )
        if log_res.returncode == 0 and log_res.stdout:
            dir_counts: Counter[str] = Counter()
            for raw_line in log_res.stdout.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("==="):
                    recent_commit_count += 1
                    continue
                rel = line.replace("\\", "/")
                if "/" not in rel:
                    continue
                top_dir = rel.split("/", 1)[0].strip()
                if top_dir:
                    dir_counts[top_dir] += 1
            hot_modules = [d for d, _ in dir_counts.most_common(5)]
    except (OSError, subprocess.SubprocessError):
        pass

    if recent_commit_count == 0 and direct_reflog_count > 0:
        recent_commit_count = min(direct_reflog_count, 12)

    return recent_commit_count, active_branch, has_remote, hot_modules


@dataclass(frozen=True)
class ProjectContext:
    """Read-only snapshot of live repository context for emergent skill interviews."""

    repo_name: str
    languages: list[str] = field(default_factory=list)
    fractalpus_version: str = "unknown"
    scar_count: int = 0
    scar_titles: list[str] = field(default_factory=list)
    friction_events_count: int = 0
    smartscripts_count: int = 0
    shift_handoffs_count: int = 0
    active_gear: str = "standard"
    autonomy_profile: str = "balanced"
    recent_commit_count: int = 0
    active_branch: str = "unknown"
    is_greenfield: bool = False
    has_remote: bool = False
    has_ops_config: bool = False
    openrouter_key_configured: bool = False
    jev_key_configured: bool = False
    hot_modules: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_name": self.repo_name,
            "languages": list(self.languages),
            "fractalpus_version": self.fractalpus_version,
            "scar_count": self.scar_count,
            "scar_titles": list(self.scar_titles),
            "friction_events_count": self.friction_events_count,
            "smartscripts_count": self.smartscripts_count,
            "shift_handoffs_count": self.shift_handoffs_count,
            "active_gear": self.active_gear,
            "autonomy_profile": self.autonomy_profile,
            "recent_commit_count": self.recent_commit_count,
            "active_branch": self.active_branch,
            "is_greenfield": self.is_greenfield,
            "has_remote": self.has_remote,
            "has_ops_config": self.has_ops_config,
            "openrouter_key_configured": self.openrouter_key_configured,
            "jev_key_configured": self.jev_key_configured,
            "hot_modules": list(self.hot_modules),
        }

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def __contains__(self, key: object) -> bool:
        return key in self.to_dict()

    def keys(self) -> Any:
        return self.to_dict().keys()


def inspect_project_context(repo_root: Path) -> ProjectContext:
    """Safely inspect live repository context without exposing secrets."""
    root = Path(repo_root).resolve()
    ops_dir = root / ".ops"

    languages = _detect_languages(root)
    version = _detect_fractalpus_version(root)
    scar_count, scar_titles = _scan_scars(ops_dir)
    friction_events_count = _count_friction_events(ops_dir)
    smartscripts_count = _count_smartscripts(root, ops_dir)
    shift_handoffs_count = _count_shift_handoffs(ops_dir)
    active_gear, autonomy_profile = _read_config_defaults(root, ops_dir)
    recent_commit_count, active_branch, has_remote, hot_modules = _inspect_git(root)
    is_greenfield = recent_commit_count == 0
    has_ops_config = (ops_dir / "fractalpus.json").is_file()
    openrouter_key_configured = _detect_env_key_configured(root, "OPENROUTER_API_KEY")
    jev_key_configured = _detect_env_key_configured(root, "JEV_API_KEY")

    return ProjectContext(
        repo_name=root.name,
        languages=languages,
        fractalpus_version=version,
        scar_count=scar_count,
        scar_titles=scar_titles,
        friction_events_count=friction_events_count,
        smartscripts_count=smartscripts_count,
        shift_handoffs_count=shift_handoffs_count,
        active_gear=active_gear,
        autonomy_profile=autonomy_profile,
        recent_commit_count=recent_commit_count,
        active_branch=active_branch,
        is_greenfield=is_greenfield,
        has_remote=has_remote,
        has_ops_config=has_ops_config,
        openrouter_key_configured=openrouter_key_configured,
        jev_key_configured=jev_key_configured,
        hot_modules=hot_modules,
    )


@dataclass(frozen=True)
class InterviewQuestion:
    """A single adaptive question compatible with Antigravity's ask_question schema."""

    key: str
    question: str
    options: list[str]
    is_multi_select: bool = False
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "question": self.question,
            "options": list(self.options),
            "is_multi_select": self.is_multi_select,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class InterviewRound:
    """A coherent round of adaptive interview questions."""

    round_number: int
    title: str
    questions: list[InterviewQuestion]

    def to_dict(self) -> dict[str, Any]:
        return {
            "round_number": self.round_number,
            "title": self.title,
            "questions": [q.to_dict() for q in self.questions],
        }


@dataclass(frozen=True)
class EmergentInterviewPlan:
    """Multi-round emergent interview plan tailored to a skill and live repo context."""

    skill_name: str
    context: ProjectContext
    rounds: list[InterviewRound]

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_name": self.skill_name,
            "context": self.context.to_dict(),
            "rounds": [r.to_dict() for r in self.rounds],
        }


def _recommend(first: str, rest: list[str]) -> list[str]:
    return [f"{_RECOMMENDED_PREFIX}{first}", *rest]


def _build_depth_question(skill_name: str, context: ProjectContext) -> InterviewQuestion:
    is_complex = (
        len(context.languages) > 1
        or context.shift_handoffs_count > 0
        or context.scar_count >= 3
        or context.friction_events_count >= 10
    )
    if is_complex:
        options = _recommend(
            "deep — Full diagnostic & multi-pass synthesis",
            [
                "standard — Balanced coverage and runtime",
                "quick — Fast summary of top signals only",
            ],
        )
        rationale = (
            f"Detected multi-signal repo context "
            f"({len(context.languages)} languages, {context.scar_count} scars, "
            f"{context.shift_handoffs_count} handoffs)."
        )
    else:
        options = _recommend(
            "standard — Balanced coverage and runtime",
            [
                "quick — Fast summary of top signals only",
                "deep — Full diagnostic & multi-pass synthesis",
            ],
        )
        rationale = f"Standard depth fits current repo complexity for '{skill_name}'."

    return InterviewQuestion(
        key="depth",
        question=f"How deep should '{skill_name}' run for {context.repo_name}?",
        options=options,
        is_multi_select=False,
        rationale=rationale,
    )


def _build_gearing_question(skill_name: str, context: ProjectContext) -> InterviewQuestion:
    if len(context.languages) > 1 or context.shift_handoffs_count > 0:
        options = _recommend(
            "swarm — Parallel specialist lanes for cross-module signals",
            [
                "focused — Single coordinated lane",
                f"inherit — Keep repo default ({context.active_gear})",
            ],
        )
        rationale = (
            f"Multi-language or active-handoff state detected on branch '{context.active_branch}'."
        )
    else:
        options = _recommend(
            f"inherit — Keep repo default ({context.active_gear})",
            [
                "focused — Single coordinated lane",
                "swarm — Parallel specialist lanes",
            ],
        )
        rationale = f"Aligns with repo active_gear='{context.active_gear}'."

    return InterviewQuestion(
        key="gearing",
        question=f"Which execution gearing should '{skill_name}' use?",
        options=options,
        is_multi_select=False,
        rationale=rationale,
    )


def _build_focus_areas_question(skill_name: str, context: ProjectContext) -> InterviewQuestion:
    candidates: list[str] = []
    has_scars_or_friction = context.scar_count > 0 or context.friction_events_count > 0

    if has_scars_or_friction:
        candidates.append(
            f"scars_and_friction — Recent scars ({context.scar_count}) "
            f"& friction events ({context.friction_events_count})"
        )

    if skill_name == "feedback":
        candidates.extend(
            [
                "redaction_audit — Privacy & secret-stripping verification",
                "workflow_friction — Tooling, hooks, and prompt bottlenecks",
                "skill_ergonomics — Skill UX and adaptive defaults",
            ]
        )
    elif skill_name == "podcast":
        candidates.extend(
            [
                "architecture_highlights — Design decisions and trade-offs",
                "recent_commits — Narrative from recent repo activity",
                "lessons_learned — Scars, wins, and next shift goals",
            ]
        )
    elif skill_name in {"status", "swarm-status"}:
        candidates.extend(
            [
                "active_blockers — Stuck lanes, failing gates, and open risks",
                "velocity_and_handoffs — Branch progress and shift handoffs",
                "health_checks — Doctor/capability verification summary",
            ]
        )
    elif skill_name == "research-plan":
        candidates.extend(
            [
                "evidence_gaps — Unknowns requiring experiments or docs",
                "architecture_options — Alternative designs and trade-offs",
                "risk_mitigation — Validation gates and fallback plans",
            ]
        )
    elif skill_name in {
        "brainstorm",
        "mega-plan",
        "ship",
        "guide",
        "exorcise",
        "recover-intent",
        "ambitionmaxx",
    }:
        hot_label = ", ".join(context.hot_modules[:3]) if context.hot_modules else context.repo_name
        lang_label = ", ".join(context.languages) if context.languages else "current stack"
        scar_label = ", ".join(context.scar_titles[:2]) if context.scar_titles else "known failure modes"

        if skill_name == "brainstorm":
            candidates.extend(
                [
                    f"hot_module_ideas — Explore high-leverage ideas in {hot_label}",
                    f"cross_stack_synergy — Bridge {lang_label} boundaries for cleaner UX",
                    f"scar_turnaround — Turn {scar_label} into structural advantages",
                ]
            )
        elif skill_name == "mega-plan":
            candidates.extend(
                [
                    f"hot_module_waves — Sequence parallel waves across {hot_label}",
                    f"stack_integration — Coordinate {lang_label} interfaces and contracts",
                    f"scar_hardening — Bake gates against {scar_label} into the plan",
                ]
            )
        elif skill_name == "ship":
            candidates.extend(
                [
                    f"hot_module_verification — Gate and verify changes in {hot_label}",
                    f"stack_build_gates — Run {lang_label} test, lint, and packaging checks",
                    f"regression_guards — Confirm no regressions on {scar_label}",
                ]
            )
        elif skill_name == "guide":
            candidates.extend(
                [
                    f"hot_module_walkthrough — Walk through active work in {hot_label}",
                    f"stack_onboarding — Explain {lang_label} layout and conventions",
                    f"pitfall_avoidance — Highlight lessons from {scar_label}",
                ]
            )
        elif skill_name == "exorcise":
            candidates.extend(
                [
                    f"scar_root_causes — Eliminate recurring failures ({scar_label})",
                    f"hot_module_cleanup — Remove dead code and debt in {hot_label}",
                    f"stack_hygiene — Tighten {lang_label} invariants and safety gates",
                ]
            )
        elif skill_name == "recover-intent":
            candidates.extend(
                [
                    f"hot_module_history — Reconstruct intent from recent activity in {hot_label}",
                    f"stack_architecture — Map {lang_label} boundaries and entrypoints",
                    f"scar_lessons — Extract constraints implied by {scar_label}",
                ]
            )
        else:  # ambitionmaxx
            candidates.extend(
                [
                    f"hot_module_breakthrough — 10x upgrade for {hot_label}",
                    f"stack_multiplier — Unlock new capabilities across {lang_label}",
                    f"scar_elimination — Permanently obsolete {scar_label}",
                ]
            )
    else:
        candidates.extend(
            [
                "recent_changes — Current branch and commit deltas",
                "quality_gates — Tests, lints, and safety checks",
                "automation_leverage — SmartScripts and workflow efficiency",
            ]
        )

    if context.smartscripts_count > 0:
        candidates.append(
            f"smartscripts — Review {context.smartscripts_count} repo smartscript(s)"
        )

    first, rest = candidates[0], candidates[1:]
    rationale = (
        "Surfaced scars/friction first because live telemetry is non-empty."
        if has_scars_or_friction
        else f"Tailored focus areas for '{skill_name}'."
    )
    return InterviewQuestion(
        key="focus_areas",
        question=f"Which focus areas should '{skill_name}' prioritize?",
        options=_recommend(first, rest),
        is_multi_select=True,
        rationale=rationale,
    )


def _build_skill_specific_round1_questions(
    skill_name: str, context: ProjectContext
) -> list[InterviewQuestion]:
    questions: list[InterviewQuestion] = []
    if skill_name == "feedback":
        questions.append(
            InterviewQuestion(
                key="redaction_tier",
                question="What redaction strictness should be applied before sharing feedback?",
                options=_recommend(
                    "strict — Strip paths, usernames, tokens, and internal repo slugs",
                    [
                        "standard — Redact secrets, tokens, emails, IPs, and local paths",
                        "paranoid — Also strip fenced code blocks and tracebacks",
                    ],
                ),
                is_multi_select=False,
                rationale="Protects local privacy while preserving diagnostic signal.",
            )
        )
        questions.append(
            InterviewQuestion(
                key="system_specs_level",
                question="How much system/environment metadata should be included?",
                options=_recommend(
                    "os_only — OS name, release, and platform family only",
                    [
                        "none — Omit all system specs",
                        "full_specs — Include CPU, RAM, and GPU info",
                    ],
                ),
                is_multi_select=False,
                rationale="Minimizes fingerprinting while aiding triage.",
            )
        )
    elif skill_name == "podcast":
        questions.append(
            InterviewQuestion(
                key="target_outputs",
                question="Which podcast artifacts should be generated?",
                options=_recommend(
                    "script_and_notes — Episode script plus structured show notes",
                    [
                        "script_only — Ready-to-read narration script",
                        "executive_brief — Concise 2-minute summary outline",
                    ],
                ),
                is_multi_select=False,
                rationale=f"Uses context from {context.recent_commit_count} commits on '{context.active_branch}'.",
            )
        )
    return questions


def _build_followup_round(
    skill_name: str,
    context: ProjectContext,
    prior_answers: dict[str, Any],
) -> InterviewRound | None:
    followup_questions: list[InterviewQuestion] = []

    raw_depth = _strip_recommended(str(prior_answers.get("depth", "")))
    if raw_depth.lower().startswith("deep"):
        followup_questions.append(
            InterviewQuestion(
                key="deep_scope",
                question=f"For deep '{skill_name}' mode, which extra evidence pass should run?",
                options=_recommend(
                    "cross_shift_diff — Compare recent commits and handoff notes",
                    [
                        "full_scar_trace — Include scar titles and root-cause summaries",
                        "gate_receipts — Run read-only verification checks",
                    ],
                ),
                is_multi_select=True,
                rationale="Triggered because prior answer selected depth=deep.",
            )
        )

    raw_specs = _strip_recommended(str(prior_answers.get("system_specs_level", "")))
    if raw_specs and not raw_specs.lower().startswith("none"):
        followup_questions.append(
            InterviewQuestion(
                key="system_specs_preview",
                question="Require an interactive preview of sanitized system specs before writing output?",
                options=_recommend(
                    "yes — Show sanitized summary before finalizing",
                    ["no — Apply policy automatically"],
                ),
                is_multi_select=False,
                rationale="Triggered because system_specs_level includes environment metadata.",
            )
        )

    raw_redaction = _strip_recommended(str(prior_answers.get("redaction_tier", "")))
    if raw_redaction.lower().startswith("minimal"):
        followup_questions.append(
            InterviewQuestion(
                key="redaction_confirm",
                question="Minimal redaction may retain repo-internal names. Keep strict path scrubbing?",
                options=_recommend(
                    "yes — Always scrub absolute local paths and usernames",
                    ["no — Keep relative paths only"],
                ),
                is_multi_select=False,
                rationale="Safety follow-up when redaction_tier=minimal.",
            )
        )

    raw_focus = prior_answers.get("focus_areas")
    if raw_focus:
        focus_text = (
            " ".join(str(item) for item in raw_focus if item is not None)
            if isinstance(raw_focus, (list, tuple, set))
            else str(raw_focus)
        )
        if "scar" in focus_text.lower() or "friction" in focus_text.lower():
            scar_hint = (
                f" (e.g. {', '.join(context.scar_titles[:2])})"
                if context.scar_titles
                else ""
            )
            followup_questions.append(
                InterviewQuestion(
                    key="friction_window",
                    question=f"Which scar/friction window should be analyzed{scar_hint}?",
                    options=_recommend(
                        "recent — Last shift and active branch events",
                        [
                            "all — Entire .ops/ history",
                            "high_severity — Only blocking failures and regressions",
                        ],
                    ),
                    is_multi_select=False,
                    rationale="Triggered because focus_areas includes scars/friction.",
                )
            )

    if not followup_questions:
        return None

    return InterviewRound(
        round_number=2,
        title=f"Follow-up calibration for '{skill_name}'",
        questions=followup_questions,
    )


def _build_onboarding_round1_questions(context: ProjectContext) -> list[InterviewQuestion]:
    """Build a crisp, plain-English, repo-aware 3-question Round 1 for onboarding skills."""
    stack_label = ", ".join(context.languages) if context.languages else "no stack detected yet"

    if context.is_greenfield:
        autonomy_question = (
            f"How much autonomy should Fractalpus have in {context.repo_name} "
            f"(brand-new empty repo, 0 commits)?"
        )
        autonomy_rationale = (
            f"Detected brand-new empty repo (0 commits; {stack_label}). "
            "Balanced autonomy lets Fractalpus scaffold safely while checking in on risky actions."
        )
    else:
        autonomy_question = (
            f"How much autonomy should Fractalpus have in {context.repo_name} "
            f"({stack_label}, {context.recent_commit_count} commits)?"
        )
        autonomy_rationale = (
            f"Detected existing {stack_label} codebase ({context.recent_commit_count} commits "
            f"on '{context.active_branch}'). Balanced autonomy keeps local work fast and safe."
        )

    autonomy_q = InterviewQuestion(
        key="autonomy_profile",
        question=autonomy_question,
        options=_recommend(
            "balanced — Auto-run safe local work; pause before risky or external actions",
            [
                "guided — Check in before multi-file edits or external actions",
                "autonomous — Maximum parallel speed; pause only on destructive or payment walls",
            ],
        ),
        is_multi_select=False,
        rationale=autonomy_rationale,
    )

    if context.is_greenfield:
        remote_hint = (
            "a git remote is already connected"
            if context.has_remote
            else "no git remote yet (can be added later)"
        )
        setup_q = InterviewQuestion(
            key="setup_mode",
            question=f"How would you like to start {context.repo_name} ({remote_hint})?",
            options=_recommend(
                "scaffold_baseline — Capture your project vision, scaffold a clean baseline, and connect a git remote later",
                [
                    "goal_first — Write starter .ops/ config and jump straight into your first feature",
                    "minimal_init — Write .ops/ config only and let you take the wheel",
                ],
            ),
            is_multi_select=False,
            rationale="Greenfield repo (0 commits) detected; scaffolding a clean baseline avoids boilerplate.",
        )
    else:
        ops_hint = "existing .ops/ config found" if context.has_ops_config else "no .ops/ config yet"
        setup_q = InterviewQuestion(
            key="setup_mode",
            question=(
                f"How should Fractalpus onboard onto {context.repo_name} "
                f"({stack_label}, {context.recent_commit_count} commits; {ops_hint})?"
            ),
            options=_recommend(
                f"map_and_recover — Map the existing {stack_label} codebase, recover project intent, and initialize .ops/",
                [
                    "goal_first — Initialize .ops/ quickly and jump straight into a goal",
                    "minimal_init — Write .ops/ config only without scanning commit history",
                ],
            ),
            is_multi_select=False,
            rationale=(
                f"Existing repository ({context.recent_commit_count} commits) detected; "
                "mapping code and recovering intent gives agents immediate context."
            ),
        )

    missing_keys: list[str] = []
    if not context.openrouter_key_configured:
        missing_keys.append("OpenRouter")
    if not context.jev_key_configured:
        missing_keys.append("Jev")

    if missing_keys:
        keys_note = (
            "Fractalpus works $0 out-of-the-box without API keys; "
            f"optional {'/'.join(missing_keys)} keys can be added anytime via [setup-keys](slashCommand;setup-keys)."
        )
    else:
        keys_note = "Optional OpenRouter and Jev API keys are already configured."

    features_q = InterviewQuestion(
        key="optional_features",
        question=f"Which optional capabilities do you want enabled? ({keys_note})",
        options=_recommend(
            "ghost_hands — Browser & desktop automation (auto-pauses on logins, payments, and external posts)",
            [
                "background_autopilot — Periodic background health checks and shift handoffs",
                "none — Keep setup minimal for now",
            ],
        ),
        is_multi_select=True,
        rationale=keys_note,
    )

    return [autonomy_q, setup_q, features_q]


def _safe_positive_int(value: Any, default: int = 1) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value if value > 0 else default
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0:
            return default
        return int(value)
    return default


def _apply_learned_preferences_to_questions(
    questions: list[InterviewQuestion],
    learned_prefs: dict[str, dict[str, Any]],
) -> list[InterviewQuestion]:
    """Promote learned preference choices to first position with '(Recommended) ' prefix."""
    if not isinstance(learned_prefs, dict) or not learned_prefs:
        return questions

    updated: list[InterviewQuestion] = []
    for q in questions:
        pref = learned_prefs.get(q.key)
        if not isinstance(pref, dict):
            updated.append(q)
            continue
        target_value = str(pref.get("value", "")).strip().lower()
        if not target_value:
            updated.append(q)
            continue

        stripped_options = [_strip_recommended(opt) for opt in q.options]
        match_idx: int | None = None
        for idx, opt in enumerate(stripped_options):
            token = _extract_choice_key(opt, "")
            if token == target_value:
                match_idx = idx
                break

        if match_idx is None:
            updated.append(q)
            continue

        promoted = stripped_options[match_idx]
        remaining = [opt for i, opt in enumerate(stripped_options) if i != match_idx]
        source = str(pref.get("source", "repo"))
        count = _safe_positive_int(pref.get("count", 1), default=1)
        total = max(_safe_positive_int(pref.get("total_observations", count), default=count), count)
        note = (
            f"Recommended from {source} learned preference "
            f"('{target_value}', {count}/{total} uses)."
        )
        rationale = f"{q.rationale} {note}".strip() if q.rationale else note
        updated.append(
            InterviewQuestion(
                key=q.key,
                question=q.question,
                options=_recommend(promoted, remaining),
                is_multi_select=q.is_multi_select,
                rationale=rationale,
            )
        )
    return updated


def generate_emergent_interview(
    skill_name: str,
    context: ProjectContext,
    *,
    prior_answers: dict[str, Any] | None = None,
    repo_root: Path | None = None,
    global_path: Path | None = None,
    use_learned_prefs: bool = True,
) -> EmergentInterviewPlan:
    """Generate a tailored multi-round interview plan for any Fractalpus skill."""
    if not isinstance(skill_name, str) or not skill_name.strip():
        raise ValueError("skill_name must be a non-empty string.")
    if not isinstance(context, ProjectContext):
        raise TypeError("context must be a ProjectContext.")
    if prior_answers is not None and not isinstance(prior_answers, dict):
        raise TypeError("prior_answers must be a dict or None.")
    normalized = _normalize_skill_name(skill_name)
    if normalized == "model-gearing":
        from fractalpus.skill_prefs.model_gearing_interview import (
            generate_model_gearing_interview,
        )

        return generate_model_gearing_interview(
            context,
            prior_answers=prior_answers,
        )

    canonical = resolve_canonical_skill_name(normalized)
    if normalized in _ONBOARDING_SKILLS:
        round1_questions = _build_onboarding_round1_questions(context)
        round1_title = f"Quick setup for '{normalized}' ({context.repo_name})"
    else:
        round1_questions = [
            _build_depth_question(normalized, context),
            _build_gearing_question(normalized, context),
            _build_focus_areas_question(normalized, context),
            *_build_skill_specific_round1_questions(canonical, context),
        ]
        round1_title = f"Emergent preferences for '{normalized}' ({context.repo_name})"

    learned_prefs: dict[str, dict[str, Any]] = {}
    if use_learned_prefs and (
        repo_root is not None
        or global_path is not None
        or os.environ.get("FRACTALPUS_SKILL_PREFS_GLOBAL", "").strip()
    ):
        learned_prefs = get_learned_preferences(
            canonical,
            repo_root=repo_root,
            global_path=global_path,
        )
        if learned_prefs:
            round1_questions = _apply_learned_preferences_to_questions(
                round1_questions,
                learned_prefs,
            )

    rounds = [
        InterviewRound(
            round_number=1,
            title=round1_title,
            questions=round1_questions,
        )
    ]

    if prior_answers:
        followup = _build_followup_round(normalized, context, prior_answers)
        if followup is not None:
            if learned_prefs:
                followup = InterviewRound(
                    round_number=followup.round_number,
                    title=followup.title,
                    questions=_apply_learned_preferences_to_questions(
                        followup.questions,
                        learned_prefs,
                    ),
                )
            rounds.append(followup)

    return EmergentInterviewPlan(
        skill_name=normalized,
        context=context,
        rounds=rounds,
    )


def _extract_choice_key(raw: Any, default: str) -> str:
    if raw is None or (isinstance(raw, float) and not math.isfinite(raw)):
        return default
    cleaned = _strip_recommended(str(raw))
    if not cleaned:
        return default
    return cleaned.split("—", 1)[0].split(" ", 1)[0].strip().lower()


def _extract_choice_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    result: list[str] = []
    for item in items:
        if item is None or (isinstance(item, float) and not math.isfinite(item)):
            continue
        cleaned = _strip_recommended(str(item))
        if not cleaned:
            continue
        key = cleaned.split("—", 1)[0].strip()
        if key and key not in result:
            result.append(key)
    return result


def build_parameterized_execution_spec(
    skill_name: str,
    context: ProjectContext,
    answers: dict[str, Any],
) -> dict[str, Any]:
    """Build a deterministic, JSON-serializable execution spec from interview answers."""
    if not isinstance(skill_name, str) or not skill_name.strip():
        raise ValueError("skill_name must be a non-empty string.")
    if not isinstance(context, ProjectContext):
        raise TypeError("context must be a ProjectContext.")
    if not isinstance(answers, dict):
        raise TypeError("answers must be a dict.")
    normalized = _normalize_skill_name(skill_name)
    if normalized == "model-gearing":
        from fractalpus.skill_prefs.model_gearing_interview import (
            build_model_gearing_execution_spec,
        )

        return build_model_gearing_execution_spec(context, answers)
    default_depth = (
        "deep"
        if (len(context.languages) > 1 or context.shift_handoffs_count > 0 or context.scar_count >= 3)
        else "standard"
    )
    depth = _extract_choice_key(answers.get("depth"), default_depth)
    gearing = _extract_choice_key(answers.get("gearing"), context.active_gear or "inherit")
    focus_areas = _extract_choice_list(answers.get("focus_areas"))
    redaction_tier = _extract_choice_key(
        answers.get("redaction_tier"),
        "strict" if normalized == "feedback" else "standard",
    )
    system_specs_level = _extract_choice_key(
        answers.get("system_specs_level"),
        "os_only" if normalized == "feedback" else "none",
    )

    target_outputs = _extract_choice_list(answers.get("target_outputs"))
    if not target_outputs:
        default_outputs: dict[str, list[str]] = {
            "feedback": ["feedback_report", "redaction_receipt"],
            "podcast": ["episode_script", "show_notes"],
            "status": ["status_summary", "action_items"],
            "research-plan": ["research_plan", "validation_gates"],
        }
        target_outputs = default_outputs.get(normalized, ["execution_summary"])

    spec: dict[str, Any] = {
        "skill_name": normalized,
        "depth": depth,
        "gearing": gearing,
        "focus_areas": focus_areas,
        "redaction_tier": redaction_tier,
        "system_specs_level": system_specs_level,
        "target_outputs": target_outputs,
        "context_summary": context.to_dict(),
        "raw_answers": dict(answers),
    }

    if normalized in _ONBOARDING_SKILLS:
        autonomy_profile = _extract_choice_key(
            answers.get("autonomy_profile"),
            context.autonomy_profile or "balanced",
        )
        setup_mode = _extract_choice_key(
            answers.get("setup_mode"),
            "scaffold_baseline" if context.is_greenfield else "map_and_recover",
        )
        optional_features = _extract_choice_list(answers.get("optional_features"))
        init_command = f"fractalpus init --autonomy {autonomy_profile} --yes"
        if context.openrouter_key_configured and context.jev_key_configured:
            keys_note = "Optional OpenRouter and Jev API keys are already configured."
        else:
            keys_note = (
                "Fractalpus works $0 out-of-the-box without API keys. "
                "Optional OpenRouter/Jev keys can be added anytime via [setup-keys](slashCommand;setup-keys)."
            )
        spec["autonomy_profile"] = autonomy_profile
        spec["setup_mode"] = setup_mode
        spec["optional_features"] = optional_features
        spec["init_command"] = init_command
        spec["keys_note"] = keys_note

    if normalized in {"feedback", "fractalpus-feedback", "submit-feedback"}:
        effective_tier = redaction_tier if redaction_tier in {"standard", "strict", "paranoid"} else "standard"
        verification = verify_redacted(json.dumps(answers, sort_keys=True), tier=effective_tier)
        spec["consent_phrase"] = CONSENT_PHRASE
        spec["redaction_preflight_passed"] = verification.passed
        if context.fractalpus_version == "unknown":
            spec["runtime_metadata"] = collect_runtime_metadata(Path.cwd())

    return spec


def render_ask_question_payload(
    round_obj: InterviewRound | EmergentInterviewPlan,
) -> list[dict[str, Any]]:
    """Render an InterviewRound or EmergentInterviewPlan into Antigravity ask_question tool schema payloads."""
    if isinstance(round_obj, EmergentInterviewPlan):
        questions = [q for r in round_obj.rounds for q in r.questions]
    elif isinstance(round_obj, InterviewRound):
        questions = round_obj.questions
    else:
        raise TypeError("round_obj must be an InterviewRound or EmergentInterviewPlan.")
    return [
        {
            "question": q.question,
            "options": list(q.options),
            "is_multi_select": q.is_multi_select,
        }
        for q in questions
    ]
