"""Emergent adaptive preference-gathering and execution-spec generator for Fractalpus skills."""

from __future__ import annotations

import importlib.metadata
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.feedback.collector import collect_runtime_metadata
from fractalpus.feedback.redactor import CONSENT_PHRASE, verify_redacted
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_RECOMMENDED_PREFIX = "(Recommended) "
_SMARTSCRIPT_SUFFIXES = {".json", ".yaml", ".yml", ".py"}
_MAX_SCAR_TITLES = 12


def _strip_recommended(value: str) -> str:
    text = value.strip()
    if text.startswith(_RECOMMENDED_PREFIX):
        return text[len(_RECOMMENDED_PREFIX) :].strip()
    return text


def _normalize_skill_name(skill_name: str) -> str:
    return skill_name.strip().lower().lstrip("/")


def _detect_languages(repo_root: Path) -> list[str]:
    languages: list[str] = []
    markers: list[tuple[str, str]] = [
        ("pyproject.toml", "Python"),
        ("setup.py", "Python"),
        ("Cargo.toml", "Rust"),
        ("package.json", "Node/TypeScript"),
        ("tsconfig.json", "Node/TypeScript"),
        ("go.mod", "Go"),
        ("Makefile", "C/Make"),
    ]
    for filename, lang in markers:
        if (repo_root / filename).exists() and lang not in languages:
            languages.append(lang)

    if "Blood" not in languages and (
        any(repo_root.glob("*.blood"))
        or ((repo_root / "src").is_dir() and any((repo_root / "src").rglob("*.blood")))
    ):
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

    return count, titles


def _count_friction_events(ops_dir: Path) -> int:
    total = 0
    if not ops_dir.is_dir():
        return 0
    for pattern in ("friction*.jsonl", "hook_events*.jsonl"):
        for path in sorted(ops_dir.glob(pattern)):
            if not path.is_file():
                continue
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    total += sum(1 for line in fh if line.strip())
            except OSError:
                continue
    return total


def _count_smartscripts(repo_root: Path, ops_dir: Path) -> int:
    total = 0
    for directory in (repo_root / "smartscripts", ops_dir / "smartscripts"):
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            if entry.is_file() and entry.suffix.lower() in _SMARTSCRIPT_SUFFIXES:
                total += 1
    return total


def _count_shift_handoffs(ops_dir: Path) -> int:
    if not ops_dir.is_dir():
        return 0
    return sum(1 for p in ops_dir.glob("*HANDOFF*") if p.is_file())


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


def _inspect_git(repo_root: Path) -> tuple[int, str]:
    recent_commit_count = 0
    active_branch = "unknown"
    kw = windows_silent_subprocess_kwargs()

    try:
        branch_res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **kw,
        )
        if branch_res.returncode == 0 and branch_res.stdout.strip():
            active_branch = branch_res.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        log_res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-list", "--count", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **kw,
        )
        if log_res.returncode == 0 and log_res.stdout.strip().isdigit():
            recent_commit_count = int(log_res.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass

    return recent_commit_count, active_branch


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
        }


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
    recent_commit_count, active_branch = _inspect_git(root)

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
    elif skill_name == "status":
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
                    "strict — Strip paths, usernames, tokens, and internal identifiers",
                    [
                        "balanced — Redact secrets and local paths, keep module names",
                        "minimal — Redact secrets only",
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
                    "basic — OS family, Python version, Fractalpus version only",
                    [
                        "none — Omit all system specs",
                        "detailed — Include sanitized tool versions and hardware class",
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
        focus_text = " ".join(raw_focus) if isinstance(raw_focus, list) else str(raw_focus)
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


def generate_emergent_interview(
    skill_name: str,
    context: ProjectContext,
    *,
    prior_answers: dict[str, Any] | None = None,
) -> EmergentInterviewPlan:
    """Generate a tailored multi-round interview plan for any Fractalpus skill."""
    normalized = _normalize_skill_name(skill_name)
    round1_questions = [
        _build_depth_question(normalized, context),
        _build_gearing_question(normalized, context),
        _build_focus_areas_question(normalized, context),
        *_build_skill_specific_round1_questions(normalized, context),
    ]
    rounds = [
        InterviewRound(
            round_number=1,
            title=f"Emergent preferences for '{normalized}' ({context.repo_name})",
            questions=round1_questions,
        )
    ]

    if prior_answers:
        followup = _build_followup_round(normalized, context, prior_answers)
        if followup is not None:
            rounds.append(followup)

    return EmergentInterviewPlan(
        skill_name=normalized,
        context=context,
        rounds=rounds,
    )


def _extract_choice_key(raw: Any, default: str) -> str:
    if raw is None:
        return default
    cleaned = _strip_recommended(str(raw))
    if not cleaned:
        return default
    return cleaned.split("—", 1)[0].split(" ", 1)[0].strip().lower()


def _extract_choice_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [raw]
    result: list[str] = []
    for item in items:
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
    normalized = _normalize_skill_name(skill_name)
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
        "strict" if normalized == "feedback" else "balanced",
    )
    system_specs_level = _extract_choice_key(
        answers.get("system_specs_level"),
        "basic" if normalized == "feedback" else "none",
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

    if normalized in {"feedback", "fractalpus-feedback"}:
        effective_tier = redaction_tier if redaction_tier in {"standard", "strict", "paranoid"} else "standard"
        verification = verify_redacted(json.dumps(answers, sort_keys=True), tier=effective_tier)
        spec["consent_phrase"] = CONSENT_PHRASE
        spec["redaction_preflight_passed"] = verification.passed
        if context.fractalpus_version == "unknown":
            spec["runtime_metadata"] = collect_runtime_metadata(Path.cwd())

    return spec


def render_ask_question_payload(round_obj: InterviewRound) -> list[dict[str, Any]]:
    """Render an InterviewRound into Antigravity ask_question tool schema payloads."""
    return [
        {
            "question": q.question,
            "options": list(q.options),
            "is_multi_select": q.is_multi_select,
        }
        for q in round_obj.questions
    ]
