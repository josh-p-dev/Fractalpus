"""Modular SmartScript-of-SmartScripts runner for ``podcast-studio``."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.podcast.pipeline import compile_cues, plan_episode, render_episode
from fractalpus.podcast.tts_providers.router import select_tts_provider
from fractalpus.smartscripts.pack_loader import load_declarative_pack

__all__ = [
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


def load_podcast_user_prefs() -> dict[str, Any]:
    """Lazily load durable user podcast preferences from ``fractalpus.skill_prefs`` if present."""
    try:
        import importlib

        mod = importlib.import_module("fractalpus.skill_prefs")
        getter = getattr(mod, "get_skill_prefs", None) or getattr(mod, "load_skill_prefs", None)
        if callable(getter):
            data = getter("podcast")
            if isinstance(data, Mapping):
                return dict(data)
    except Exception:  # noqa: BLE001
        return {}
    return {}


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
) -> dict[str, Any]:
    """Execute or dry-run the modular 6-stage ``podcast-studio`` SmartScript."""
    t0 = time.perf_counter()
    prefs = load_podcast_user_prefs()

    eff_host_count = int(host_count if host_count is not None else prefs.get("host_count", 2))
    eff_hosts = list(hosts) if hosts else (list(prefs["hosts"]) if isinstance(prefs.get("hosts"), list) else None)
    if eff_hosts and host_count is None:
        eff_host_count = len(eff_hosts)
    eff_min_minutes = int(min_minutes if min_minutes is not None else prefs.get("min_minutes", 10))
    eff_max_minutes = (
        int(max_minutes)
        if max_minutes is not None
        else (int(prefs["max_minutes"]) if prefs.get("max_minutes") is not None else None)
    )
    eff_chapters = int(chapters) if chapters is not None else (int(prefs["chapters"]) if prefs.get("chapters") is not None else None)
    eff_tone = str(tone or prefs.get("tone") or "analytical")
    eff_tech = str(technical_level or prefs.get("technical_level") or "senior")
    eff_scope = str(scope or prefs.get("scope") or "deep_dive")
    eff_metaphor = str(metaphor or prefs.get("metaphor") or "default")
    eff_tts = str(tts_provider or prefs.get("tts_provider") or ("script_only" if not render else "auto"))
    eff_voices = (
        [str(v).strip() for v in voices if str(v).strip()]
        if voices
        else (list(prefs["voices"]) if isinstance(prefs.get("voices"), list) else ["af_heart", "am_michael"])
    )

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
        "voices": eff_voices,
        "speed": speed,
        "render": bool(render and eff_tts != "script_only"),
        "deterministic": bool(deterministic),
    }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "smartscript_id": "podcast-studio",
            "effective_config": effective_config,
            "plan": plan,
            "stages": stages,
            "tts_routing_receipt": routing,
            "elapsed_seconds": round(time.perf_counter() - t0, 3),
        }

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    active_ids = {s["id"] for s in stages if s["active"]}
    stage_timings: dict[str, float] = {}

    from fractalpus.humanizer.longform_podcast_portal import produce_longform_podcast

    st_t0 = time.perf_counter()
    want_render = bool(
        render
        and eff_tts != "script_only"
        and "stage_5_tts_render" in active_ids
        and "stage_6_master_and_qa" in active_ids
    )
    portal_receipt = produce_longform_podcast(
        topic=topic,
        out_dir=out,
        source_text=source_text,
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
        (out / "cuesheet.json").write_text(json.dumps(cuesheet, indent=2, sort_keys=True), encoding="utf-8")
        stage_timings["stage_4_cuesheet_compile"] = round(time.perf_counter() - st4_t0, 3)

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
            source_text=source_text if source_text.strip() else None,
            deterministic_qa=True,
        )
        stage_timings["stages_5_to_6_render_and_qa"] = round(time.perf_counter() - st5_t0, 3)

    ok = bool(portal_receipt.get("ok")) and (True if not want_render else bool((render_receipt or {}).get("ok")))
    studio_receipt: dict[str, Any] = {
        "schema_version": "PodcastStudioReceiptV1",
        "ok": ok,
        "dry_run": False,
        "smartscript_id": "podcast-studio",
        "effective_config": effective_config,
        "plan": plan,
        "stages": stages,
        "stage_timings_seconds": stage_timings,
        "tts_routing_receipt": (render_receipt or {}).get("tts_routing_receipt") or routing,
        "script_path": str(script_path),
        "cuesheet_path": str(out / "cuesheet.json") if (out / "cuesheet.json").is_file() else None,
        "portal_receipt": portal_receipt,
        "render_receipt": render_receipt,
        "elapsed_seconds": round(time.perf_counter() - t0, 3),
    }
    (out / "studio_receipt.json").write_text(
        json.dumps(studio_receipt, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return studio_receipt
