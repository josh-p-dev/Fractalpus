"""Modular SmartScript-of-SmartScripts runner for ``podcast-studio``."""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.podcast.glossary import apply_glossary_to_cuesheet
from fractalpus.podcast.pipeline import compile_cues, plan_episode, render_episode
from fractalpus.podcast.tts_providers.router import select_tts_provider
from fractalpus.podcast.voice_preview import (
    generate_voice_preview,
    get_kokoro_voice_pack_status,
    list_kokoro_voices,
)
from fractalpus.smartscripts.pack_loader import load_declarative_pack
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "DEFAULT_PODCAST_VOICE_POOL",
    "STUDIO_STAGE_IDS",
    "load_podcast_user_prefs",
    "resolve_stage_plan",
    "run_podcast_studio",
]

STUDIO_STAGE_IDS: tuple[str, ...] = (
    "stage_1_research_swarm",
    "stage_2_humanizer_showrunner",
    "stage_3_anti_slop_gate",
    "stage_4_cuesheet_compile",
    "stage_5_tts_render",
    "stage_6_master_and_qa",
)

_SCRIPT_STAGE_IDS: tuple[str, ...] = (
    "stage_1_research_swarm",
    "stage_2_humanizer_showrunner",
    "stage_3_anti_slop_gate",
)

DEFAULT_PODCAST_VOICE_POOL: tuple[str, ...] = (
    "af_heart",
    "am_michael",
    "af_bella",
    "am_fenrir",
)

_SOURCE_RANK: dict[str, int] = {
    "default": 0,
    "global": 1,
    "repo": 2,
    "explicit": 3,
}

_SKIP_TOP_LEVEL_NAMES: frozenset[str] = frozenset({".git", "__pycache__", "node_modules"})
_README_EXCERPT_CHARS = 4000
_PYPROJECT_EXCERPT_CHARS = 2500
_GIT_LOG_LIMIT = 15
_GIT_LOG_TIMEOUT_SECONDS = 10.0


def _read_bounded_excerpt(path: Path, limit: int) -> str:
    """Read up to ``limit`` UTF-8 characters from ``path`` if it is a readable file."""
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not text:
        return ""
    return text[:limit].rstrip()


def _collect_git_log_oneline(root: Path, *, limit: int = _GIT_LOG_LIMIT) -> str:
    """Return bounded ``git log -n <limit> --oneline`` output for ``root``, or ``""``."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "log", "-n", str(int(limit)), "--oneline"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_LOG_TIMEOUT_SECONDS,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _gather_repo_context(repo_root: Path | str, *, scope: str) -> str:
    """Gather bounded, grounded repository context for ``whole_repo`` or ``recent_changes``."""
    root = Path(repo_root)
    norm_scope = scope.strip().lower()
    if not root.is_dir():
        return ""

    if norm_scope == "recent_changes":
        try:
            from fractalpus.humanizer.longform_podcast_portal import (
                build_recent_changes_dossier,
            )

            dossier = build_recent_changes_dossier(root)
            if dossier and dossier.strip():
                return dossier.strip()
        except (OSError, RuntimeError, ValueError, ImportError, subprocess.SubprocessError):
            dossier = ""
        git_log = _collect_git_log_oneline(root)
        return f"## Recent Git Commits\n\n{git_log}" if git_log else ""

    if norm_scope != "whole_repo":
        return ""

    sections: list[str] = []

    readme_excerpt = _read_bounded_excerpt(root / "README.md", _README_EXCERPT_CHARS)
    if readme_excerpt:
        sections.append(f"## README.md\n\n{readme_excerpt}")

    pyproject_excerpt = _read_bounded_excerpt(root / "pyproject.toml", _PYPROJECT_EXCERPT_CHARS)
    if pyproject_excerpt:
        sections.append(f"## pyproject.toml\n\n```toml\n{pyproject_excerpt}\n```")

    try:
        entries = sorted(
            entry.name + ("/" if entry.is_dir() else "")
            for entry in root.iterdir()
            if not entry.name.startswith(".") and entry.name not in _SKIP_TOP_LEVEL_NAMES
        )
    except OSError:
        entries = []
    if entries:
        layout_lines = "\n".join(f"- {name}" for name in entries)
        sections.append(f"## Top-Level Layout\n\n{layout_lines}")

    git_log = _collect_git_log_oneline(root)
    if git_log:
        sections.append(f"## Recent Git Commits\n\n{git_log}")

    return "\n\n".join(sections).strip()


def _sha256_file(path: Path) -> str | None:
    """Return the hex SHA-256 digest of ``path``, or ``None`` if unavailable."""
    if not path.is_file():
        return None
    try:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _resolve_podcast_prefs_with_sources(
    repo_root: Path | str | None = None,
    *,
    global_path: Path | str | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Resolve effective podcast preferences and their precedence sources."""
    try:
        from fractalpus.skill_prefs import resolve_skill_config

        resolved = resolve_skill_config(
            "podcast",
            repo_root=repo_root,
            global_path=global_path,
        )
        effective = resolved.get("effective_config")
        sources = resolved.get("sources")
        eff_dict = dict(effective) if isinstance(effective, Mapping) else {}
        src_dict = {str(k): str(v) for k, v in sources.items()} if isinstance(sources, Mapping) else {}
        return eff_dict, src_dict
    except Exception:  # noqa: BLE001
        return {}, {}


def load_podcast_user_prefs(
    repo_root: Path | str | None = None,
    *,
    global_path: Path | str | None = None,
) -> dict[str, Any]:
    """Load effective durable user podcast preferences from ``fractalpus.skill_prefs``."""
    effective, _sources = _resolve_podcast_prefs_with_sources(
        repo_root=repo_root,
        global_path=global_path,
    )
    return effective


def _load_studio_pack() -> dict[str, Any]:
    """Load ``podcast-studio.smartscript.json`` via pack_loader or local repo fallback."""
    try:
        return load_declarative_pack("podcast-studio")
    except (FileNotFoundError, KeyError):
        local_path = (
            Path(__file__).resolve().parents[2]
            / "smartscripts"
            / "packs"
            / "podcast-studio.smartscript.json"
        )
        return dict(json.loads(local_path.read_text(encoding="utf-8")))


def resolve_stage_plan(
    *,
    from_stage: str | None = None,
    stop_after: str | None = None,
    skip_stages: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Resolve the active 6-stage DAG from ``podcast-studio.smartscript.json``."""
    pack = _load_studio_pack()
    raw_stages = pack.get("stages") if isinstance(pack.get("stages"), list) else []
    stage_ids = [str(s.get("id") or "") for s in raw_stages if isinstance(s, Mapping)]

    start_idx = 0
    if from_stage and from_stage in stage_ids:
        start_idx = stage_ids.index(from_stage)
    end_idx = len(stage_ids) - 1
    if stop_after and stop_after in stage_ids:
        end_idx = stage_ids.index(stop_after)

    skip_set = {str(s).strip() for s in skip_stages if str(s).strip()}
    resolved: list[dict[str, Any]] = []
    for idx, stage in enumerate(raw_stages):
        if not isinstance(stage, Mapping):
            continue
        sid = str(stage.get("id") or "")
        active = (start_idx <= idx <= end_idx) and (sid not in skip_set)
        resolved.append(
            {
                "id": sid,
                "tier": str(stage.get("tier") or ""),
                "kind": str(stage.get("kind") or ""),
                "entrypoint": str(stage.get("entrypoint") or ""),
                "depends_on": list(stage.get("depends_on") or []),
                "active": active,
                "skip_reason": (
                    None
                    if active
                    else ("explicit_skip" if sid in skip_set else "outside_stage_window")
                ),
            }
        )
    return resolved


def _read_json_if_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return dict(parsed) if isinstance(parsed, Mapping) else None
    except (OSError, json.JSONDecodeError):
        return None


def _persist_stage_artifacts(
    out: Path,
    stage_statuses: Mapping[str, Mapping[str, Any]],
) -> str:
    """Persist ``stage_artifacts.json`` recording per-stage artifact paths and SHA-256 hashes."""
    artifacts_doc: dict[str, Any] = {
        "schema_version": "PodcastStageArtifactsV1",
        "stages": {},
    }
    for sid, info in stage_statuses.items():
        artifact_raw = info.get("artifact_path") or info.get("reused_artifact")
        artifact_path = Path(str(artifact_raw)) if artifact_raw else None
        sha = _sha256_file(artifact_path) if artifact_path is not None else None
        artifacts_doc["stages"][sid] = {
            "status": str(info.get("status") or ""),
            "artifact_path": str(artifact_path) if artifact_path is not None else None,
            "sha256": sha,
        }
    target = out / "stage_artifacts.json"
    target.write_text(json.dumps(artifacts_doc, indent=2, sort_keys=True), encoding="utf-8")
    return str(target)


def run_podcast_studio(
    *,
    topic: str,
    out_dir: Path | str,
    source_text: str = "",
    repo_root: Path | str = ".",
    hosts: Sequence[str] | None = None,
    host_count: int | None = None,
    min_minutes: int | None = None,
    max_minutes: int | None = None,
    chapters: int | None = None,
    wpm: int = 148,
    tone: str | None = None,
    technical_level: str | None = None,
    scope: str | None = None,
    metaphor: str | None = None,
    tts_provider: str | None = None,
    voices: Sequence[str] | None = None,
    speed: float = 1.0,
    render: bool = True,
    deterministic: bool = False,
    from_stage: str | None = None,
    stop_after: str | None = None,
    skip_stages: Sequence[str] = (),
    dry_run: bool = False,
    tts_providers: Mapping[str, Any] | None = None,
    client_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    jev_fn: Callable[..., Any] | None = None,
    global_prefs_path: Path | str | None = None,
    glossary_overrides: Mapping[str, str] | None = None,
    preferred_accelerator: str | None = None,
    emit_voice_previews: bool = False,
) -> dict[str, Any]:
    """Execute or dry-run the modular 6-stage ``podcast-studio`` SmartScript."""
    t0 = time.perf_counter()
    prefs, sources = _resolve_podcast_prefs_with_sources(
        repo_root=repo_root,
        global_path=global_prefs_path,
    )

    if host_count is not None:
        eff_host_count = int(host_count)
        host_count_rank = _SOURCE_RANK["explicit"]
    else:
        eff_host_count = int(prefs.get("host_count", 2))
        host_count_rank = _SOURCE_RANK.get(sources.get("host_count", "default"), 0)

    if hosts:
        eff_hosts: list[str] = [str(h).strip() for h in hosts if str(h).strip()]
        if host_count is None:
            eff_host_count = len(eff_hosts)
    else:
        prefs_hosts = prefs.get("hosts")
        hosts_src = sources.get("hosts", "default")
        hosts_rank = _SOURCE_RANK.get(hosts_src, 0)
        if (
            isinstance(prefs_hosts, list)
            and prefs_hosts
            and hosts_src != "default"
            and (hosts_rank >= host_count_rank or len(prefs_hosts) == eff_host_count)
        ):
            eff_hosts = [str(h).strip() for h in prefs_hosts if str(h).strip()]
            if host_count is None and hosts_rank > host_count_rank:
                eff_host_count = len(eff_hosts)
        else:
            from fractalpus.skill_prefs.schemas import default_hosts_for_count

            eff_hosts = default_hosts_for_count(eff_host_count)

    eff_min_minutes = int(min_minutes if min_minutes is not None else prefs.get("min_minutes", 10))
    eff_max_minutes = (
        int(max_minutes)
        if max_minutes is not None
        else (int(prefs["max_minutes"]) if prefs.get("max_minutes") is not None else None)
    )
    eff_chapters = (
        int(chapters)
        if chapters is not None
        else (int(prefs["chapters"]) if prefs.get("chapters") is not None else None)
    )
    eff_tone = str(tone or prefs.get("tone") or "analytical")
    eff_tech = str(technical_level or prefs.get("technical_level") or "senior")
    eff_scope = str(scope or prefs.get("scope") or "deep_dive")
    eff_metaphor = str(metaphor or prefs.get("metaphor") or "default")
    eff_tts = str(
        tts_provider or prefs.get("tts_provider") or ("script_only" if not render else "auto")
    )

    raw_voices = (
        [str(v).strip() for v in voices if str(v).strip()]
        if voices
        else (
            [str(v).strip() for v in prefs["voices"] if str(v).strip()]
            if isinstance(prefs.get("voices"), list)
            else []
        )
    )
    voice_catalog = list_kokoro_voices()
    catalog_voice_ids = tuple(
        str(entry["id"]) for entry in voice_catalog if entry.get("id")
    )
    fallback_voice_pool = catalog_voice_ids or DEFAULT_PODCAST_VOICE_POOL
    eff_voices: list[str] = list(raw_voices)
    if len(eff_voices) < eff_host_count:
        for candidate in fallback_voice_pool:
            if candidate not in eff_voices:
                eff_voices.append(candidate)
            if len(eff_voices) >= eff_host_count:
                break
        while len(eff_voices) < eff_host_count:
            eff_voices.append(
                fallback_voice_pool[len(eff_voices) % len(fallback_voice_pool)]
            )
    if not eff_voices:
        eff_voices = list(fallback_voice_pool[: max(1, eff_host_count)])

    eff_accelerator: str | None
    if preferred_accelerator is not None and str(preferred_accelerator).strip():
        eff_accelerator = str(preferred_accelerator).strip().lower()
    elif prefs.get("accelerator") is not None and str(prefs.get("accelerator")).strip():
        eff_accelerator = str(prefs.get("accelerator")).strip().lower()
    else:
        eff_accelerator = None

    plan = plan_episode(
        min_minutes=eff_min_minutes,
        max_minutes=eff_max_minutes,
        wpm=wpm,
        chapters=eff_chapters or 4,
        host_count=eff_host_count,
        hosts=eff_hosts,
        tone=eff_tone,
        technical_level=eff_tech,
        scope=eff_scope,
        prefer_native=False,
    )
    stages = resolve_stage_plan(
        from_stage=from_stage,
        stop_after=stop_after,
        skip_stages=skip_stages,
    )
    routing = select_tts_provider(eff_tts, providers=tts_providers)
    kokoro_voice_pack_status = (
        get_kokoro_voice_pack_status()
        if eff_tts in ("auto", "kokoro_local", "local_first")
        else None
    )

    norm_scope = eff_scope.strip().lower()
    if source_text.strip():
        source_origin = "explicit"
    elif norm_scope == "whole_repo":
        source_origin = "auto_whole_repo"
    elif norm_scope == "recent_changes":
        source_origin = "auto_recent_changes"
    else:
        source_origin = "none"

    effective_config = {
        "topic": topic,
        "out_dir": str(out_dir),
        "host_count": plan["host_count"],
        "hosts": plan["hosts"],
        "format_kind": plan["format_kind"],
        "min_minutes": eff_min_minutes,
        "max_minutes": plan["max_minutes"],
        "chapters": eff_chapters or plan["chapters"],
        "wpm": wpm,
        "tone": eff_tone,
        "technical_level": eff_tech,
        "scope": eff_scope,
        "metaphor": eff_metaphor,
        "tts_provider": eff_tts,
        "accelerator": eff_accelerator,
        "voices": eff_voices,
        "speed": speed,
        "render": bool(render and eff_tts != "script_only"),
        "deterministic": bool(deterministic),
        "source_origin": source_origin,
    }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "smartscript_id": "podcast-studio",
            "source_origin": source_origin,
            "effective_config": effective_config,
            "plan": plan,
            "stages": stages,
            "tts_routing_receipt": routing,
            "voice_catalog": voice_catalog,
            "kokoro_voice_pack_status": kokoro_voice_pack_status,
            "voice_previews": [],
            "elapsed_seconds": round(time.perf_counter() - t0, 3),
        }

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    active_ids = {s["id"] for s in stages if s["active"]}
    stage_timings: dict[str, float] = {}
    stage_statuses: dict[str, dict[str, Any]] = {}
    executed_stages: list[str] = []
    skipped_cached_stages: list[str] = []

    script_path = out / "script.md"
    cuesheet_path = out / "cuesheet.json"
    stages_1_to_3_active = any(sid in active_ids for sid in _SCRIPT_STAGE_IDS)
    want_render = bool(
        render
        and eff_tts != "script_only"
        and "stage_5_tts_render" in active_ids
        and "stage_6_master_and_qa" in active_ids
    )

    portal_receipt: dict[str, Any] = {}
    eff_source_text = source_text
    if stages_1_to_3_active:
        from fractalpus.humanizer.longform_podcast_portal import (
            produce_longform_podcast,
        )

        if not source_text.strip() and norm_scope in ("whole_repo", "recent_changes"):
            eff_source_text = _gather_repo_context(repo_root, scope=norm_scope)
            if not eff_source_text.strip():
                raise ValueError("Empty source_text")
        elif not source_text.strip():
            eff_source_text = ""

        st_t0 = time.perf_counter()
        portal_receipt = produce_longform_podcast(
            topic=topic,
            out_dir=out,
            source_text=eff_source_text,
            repo_root=repo_root,
            min_minutes=eff_min_minutes,
            max_minutes=eff_max_minutes,
            chapters=eff_chapters,
            wpm=wpm,
            hosts=plan["hosts"],
            host_count=plan["host_count"],
            voices=eff_voices,
            speed=speed,
            tone=eff_tone,
            technical_level=eff_tech,
            scope=eff_scope,
            tts_provider=eff_tts,
            render=False,  # studio runner drives stage 4-6 explicitly for modular control
            deterministic=deterministic,
            client_fn=client_fn,
            jev_fn=jev_fn,
        )
        stage_timings["stages_1_to_3_script"] = round(time.perf_counter() - st_t0, 3)
        script_path = Path(portal_receipt["script_path"])
        for sid in _SCRIPT_STAGE_IDS:
            if sid in active_ids:
                stage_statuses[sid] = {
                    "status": "executed",
                    "artifact_path": str(script_path) if script_path.is_file() else None,
                }
                executed_stages.append(sid)
            else:
                stage_statuses[sid] = {"status": "skipped_not_active"}
    else:
        if not script_path.is_file():
            err = f"missing_cached_artifact_for_resume: {script_path}"
            for sid in _SCRIPT_STAGE_IDS:
                stage_statuses[sid] = {"status": "missing_cached_artifact", "expected_artifact": str(script_path)}
            studio_receipt: dict[str, Any] = {
                "schema_version": "PodcastStudioReceiptV1",
                "ok": False,
                "error": err,
                "dry_run": False,
                "smartscript_id": "podcast-studio",
                "source_origin": source_origin,
                "effective_config": effective_config,
                "plan": plan,
                "stages": stages,
                "resumed_from_stage": from_stage,
                "executed_stages": executed_stages,
                "skipped_cached_stages": skipped_cached_stages,
                "stage_statuses": stage_statuses,
                "stage_timings_seconds": stage_timings,
                "tts_routing_receipt": routing,
                "script_path": str(script_path),
                "cuesheet_path": str(cuesheet_path) if cuesheet_path.is_file() else None,
                "player_path": None,
                "portal_receipt": None,
                "render_receipt": None,
                "elapsed_seconds": round(time.perf_counter() - t0, 3),
            }
            _persist_stage_artifacts(out, stage_statuses)
            (out / "studio_receipt.json").write_text(
                json.dumps(studio_receipt, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            return studio_receipt

        cached_prod = _read_json_if_file(out / "production_receipt.json")
        cached_plan = _read_json_if_file(out / "episode_plan.json")
        cached_pre_qa = _read_json_if_file(out / "deliverable_qa_pre_render_receipt.json")
        portal_receipt = dict(cached_prod) if cached_prod is not None else {}
        portal_receipt.setdefault("ok", True)
        portal_receipt["script_path"] = str(script_path)
        portal_receipt["resumed_from_cache"] = True
        if cached_plan is not None:
            portal_receipt.setdefault("episode_plan", cached_plan)
        if cached_pre_qa is not None:
            portal_receipt.setdefault("deliverable_qa_pre_render_receipt", cached_pre_qa)
        for sid in _SCRIPT_STAGE_IDS:
            stage_statuses[sid] = {
                "status": "skipped_cached",
                "reused_artifact": str(script_path),
            }
            skipped_cached_stages.append(sid)

    cuesheet: dict[str, Any] | None = None
    if "stage_4_cuesheet_compile" in active_ids and script_path.is_file():
        st4_t0 = time.perf_counter()
        cuesheet = compile_cues(
            script_path.read_text(encoding="utf-8"),
            min_minutes=eff_min_minutes,
            voices=eff_voices,
            wpm=wpm,
            prefer_native=False,
        )
        cuesheet = apply_glossary_to_cuesheet(cuesheet, overrides=glossary_overrides)
        cuesheet_path.write_text(
            json.dumps(cuesheet, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        stage_timings["stage_4_cuesheet_compile"] = round(time.perf_counter() - st4_t0, 3)
        stage_statuses["stage_4_cuesheet_compile"] = {
            "status": "executed",
            "artifact_path": str(cuesheet_path),
        }
        executed_stages.append("stage_4_cuesheet_compile")
    else:
        need_cuesheet_for_resume = (
            "stage_5_tts_render" in active_ids or "stage_6_master_and_qa" in active_ids
        )
        if need_cuesheet_for_resume and not cuesheet_path.is_file():
            err = f"missing_cached_artifact_for_resume: {cuesheet_path}"
            stage_statuses["stage_4_cuesheet_compile"] = {
                "status": "missing_cached_artifact",
                "expected_artifact": str(cuesheet_path),
            }
            studio_receipt = {
                "schema_version": "PodcastStudioReceiptV1",
                "ok": False,
                "error": err,
                "dry_run": False,
                "smartscript_id": "podcast-studio",
                "source_origin": source_origin,
                "effective_config": effective_config,
                "plan": plan,
                "stages": stages,
                "resumed_from_stage": from_stage,
                "executed_stages": executed_stages,
                "skipped_cached_stages": skipped_cached_stages,
                "stage_statuses": stage_statuses,
                "stage_timings_seconds": stage_timings,
                "tts_routing_receipt": routing,
                "script_path": str(script_path),
                "cuesheet_path": None,
                "player_path": None,
                "portal_receipt": portal_receipt,
                "render_receipt": None,
                "elapsed_seconds": round(time.perf_counter() - t0, 3),
            }
            _persist_stage_artifacts(out, stage_statuses)
            (out / "studio_receipt.json").write_text(
                json.dumps(studio_receipt, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            return studio_receipt

        if cuesheet_path.is_file():
            cuesheet = _read_json_if_file(cuesheet_path)
            stage_statuses["stage_4_cuesheet_compile"] = {
                "status": "skipped_cached",
                "reused_artifact": str(cuesheet_path),
            }
            skipped_cached_stages.append("stage_4_cuesheet_compile")
        else:
            stage_statuses["stage_4_cuesheet_compile"] = {"status": "skipped_not_active"}

    render_receipt: dict[str, Any] | None = None
    if want_render and portal_receipt.get("ok"):
        st5_t0 = time.perf_counter()
        render_receipt = render_episode(
            script_path,
            out,
            min_minutes=eff_min_minutes,
            voices=eff_voices,
            wpm=wpm,
            speed=speed,
            tts_provider=eff_tts,
            tts_providers=tts_providers,
            topic=topic,
            qa_receipt=portal_receipt.get("deliverable_qa_pre_render_receipt"),
            source_text=eff_source_text if eff_source_text.strip() else None,
            deterministic_qa=True,
        )
        stage_timings["stages_5_to_6_render_and_qa"] = round(time.perf_counter() - st5_t0, 3)
        audio_artifact = (
            str(out / "podcast.mp3")
            if (out / "podcast.mp3").is_file()
            else (str(out / "podcast.wav") if (out / "podcast.wav").is_file() else None)
        )
        for sid in ("stage_5_tts_render", "stage_6_master_and_qa"):
            stage_statuses[sid] = {
                "status": "executed",
                "artifact_path": audio_artifact,
            }
            executed_stages.append(sid)
    else:
        for sid in ("stage_5_tts_render", "stage_6_master_and_qa"):
            stage_statuses.setdefault(sid, {"status": "skipped_not_active"})

    player_path: str | None = None
    if script_path.is_file() or cuesheet is not None:
        audio_candidate: Path | None = None
        for candidate_name in ("podcast.mp3", "podcast.wav"):
            cand = out / candidate_name
            if cand.is_file():
                audio_candidate = cand
                break
        try:
            from fractalpus.podcast.episode_player import generate_episode_player
        except ImportError:
            generate_episode_player = None
        if generate_episode_player is not None:
            player_out = generate_episode_player(
                out,
                title=topic,
                audio_path=audio_candidate,
                script_path=script_path if script_path.is_file() else None,
                cuesheet=cuesheet,
                show_notes_path=(
                    (out / "show_notes.md") if (out / "show_notes.md").is_file() else None
                ),
                metadata={
                    "hosts": plan["hosts"],
                    "host_count": plan["host_count"],
                    "tone": eff_tone,
                    "technical_level": eff_tech,
                    "scope": eff_scope,
                    "tts_provider": eff_tts,
                    "resumed_from_stage": from_stage,
                },
            )
            player_path = str(player_out)

    voice_previews: list[dict[str, Any]] = []
    if emit_voice_previews:
        preview_dir = out / "voice_previews"
        for voice_id in dict.fromkeys(eff_voices):
            voice_previews.append(
                generate_voice_preview(
                    voice_id,
                    out_path=preview_dir / f"{voice_id}.wav",
                    tts_provider=eff_tts,
                    providers=tts_providers,
                )
            )

    _persist_stage_artifacts(out, stage_statuses)

    ok = bool(portal_receipt.get("ok")) and (
        True if not want_render else bool((render_receipt or {}).get("ok"))
    )
    studio_receipt = {
        "schema_version": "PodcastStudioReceiptV1",
        "ok": ok,
        "dry_run": False,
        "smartscript_id": "podcast-studio",
        "source_origin": source_origin,
        "effective_config": effective_config,
        "plan": plan,
        "stages": stages,
        "resumed_from_stage": from_stage,
        "executed_stages": executed_stages,
        "skipped_cached_stages": skipped_cached_stages,
        "stage_statuses": stage_statuses,
        "stage_timings_seconds": stage_timings,
        "tts_routing_receipt": (render_receipt or {}).get("tts_routing_receipt") or routing,
        "voice_catalog": voice_catalog,
        "kokoro_voice_pack_status": kokoro_voice_pack_status,
        "voice_previews": voice_previews,
        "script_path": str(script_path),
        "cuesheet_path": str(cuesheet_path) if cuesheet_path.is_file() else None,
        "player_path": player_path,
        "portal_receipt": portal_receipt,
        "render_receipt": render_receipt,
        "elapsed_seconds": round(time.perf_counter() - t0, 3),
    }
    (out / "studio_receipt.json").write_text(
        json.dumps(studio_receipt, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return studio_receipt
