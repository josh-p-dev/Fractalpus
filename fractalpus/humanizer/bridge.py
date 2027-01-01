"""Thin Blood-first bridge for ``fractalpus humanizer`` with pure-stdlib fallback."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_NATIVE_TIMEOUT_S = 15.0
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_OPENROUTER_MODEL = "deepseek/deepseek-v4.1-flash-1214"
_ENGINE_DETERMINISTIC = "blood_s0_deterministic"
_ENGINE_YIN_YANG = "yin_yang_blood_s0+openrouter_deepseek_v4_1_1214"

METAPHOR_PACKS: dict[str, dict[str, Any]] = {
    "kitchen": {
        "title": "Busy Restaurant Kitchen",
        "summary": "Explains multi-agent orchestration like a well-run kitchen brigade.",
        "glossary": {
            "orchestrator": "head chef",
            "subagent": "line cook",
            "worktree": "separate prep station",
            "smartscript": "laminated house recipe card",
            "merge train": "expediter pass",
            "circuit breaker": "fire suppression switch",
            "telemetry": "kitchen ticket rail",
            "stigmergic": "chalkboard order-board",
            "pheromone": "sticky note on the pass",
            "fail-closed": "refuse to plate an undercooked dish",
            "idempotent": "safe to re-run without double-salting",
            "backpressure": "holding new orders until the grill clears",
        },
    },
    "pit_crew": {
        "title": "Formula Pit Crew",
        "summary": "Explains parallel lanes and safety gates like a 2-second pit stop.",
        "glossary": {
            "orchestrator": "race engineer",
            "subagent": "wheel-gun specialist",
            "worktree": "dedicated pit bay",
            "smartscript": "drilled pit-stop checklist",
            "merge train": "pit-lane release",
            "circuit breaker": "red-flag pit lock",
            "telemetry": "pit-wall timing screen",
            "stigmergic": "pit-board signal",
            "pheromone": "chalk mark on the tire",
            "fail-closed": "keep the lollipop down until every nut clicks",
            "idempotent": "safe to re-torque without stripping the bolt",
            "backpressure": "stacking cars cleanly in pit lane",
        },
    },
    "organism": {
        "title": "Living Organism",
        "summary": "Explains self-healing software like a biological body and immune system.",
        "glossary": {
            "orchestrator": "central nervous system",
            "subagent": "specialized cell",
            "worktree": "isolated cell membrane",
            "smartscript": "muscle memory reflex",
            "merge train": "clean cell division",
            "circuit breaker": "pain reflex that pulls the hand back",
            "telemetry": "vital signs monitor",
            "stigmergic": "chemical trail",
            "pheromone": "scent marker",
            "fail-closed": "immune gate that blocks bad cells",
            "idempotent": "homeostatic repeat",
            "backpressure": "pacing breath to match heart rate",
        },
    },
}

_JARGON_TERMS: tuple[str, ...] = (
    "orchestrator",
    "subagent",
    "worktree",
    "smartscript",
    "merge train",
    "circuit breaker",
    "telemetry",
    "stigmergic",
    "pheromone",
    "fail-closed",
    "idempotent",
    "backpressure",
    "conformal",
    "autophagy",
    "monorepo",
    "heuristic",
    "deterministic",
    "ephemeral",
)

_WORD_RE = re.compile(r"[A-Za-z0-9_'-]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def discover_native_binary() -> str | None:
    """Locate ``fractalpus-native`` if installed on PATH or via env override."""
    env_bin = os.environ.get("FRACTALPUS_NATIVE_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    which_hit = shutil.which("fractalpus-native")
    if which_hit:
        return which_hit

    ext = ".exe" if os.name == "nt" else ""
    home = Path.home()
    for candidate in (
        Path(".ops") / "bin" / f"fractalpus-native{ext}",
        Path("bin") / f"fractalpus-native{ext}",
        home / ".local" / "bin" / f"fractalpus-native{ext}",
        home / ".fractalpus" / "bin" / f"fractalpus-native{ext}",
    ):
        if candidate.is_file():
            return str(candidate.resolve())
    return None


def _try_native_humanizer(
    subcommand: str,
    args: Sequence[str],
    *,
    stdin_text: str | None = None,
    native_bin: str | None = None,
) -> dict[str, Any] | None:
    """Attempt Blood-first dispatch to ``fractalpus-native humanizer <subcommand>``."""
    binary = native_bin if native_bin is not None else discover_native_binary()
    if not binary:
        return None
    argv = [binary, "humanizer", subcommand, *args, "--json"]
    try:
        proc = subprocess.run(
            argv,
            input=stdin_text,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_NATIVE_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = (proc.stdout or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, Mapping):
        out = dict(parsed)
        out.setdefault("backend", "blood_native")
        return out
    return None


def _score_fallback(text: str) -> dict[str, Any]:
    words = _WORD_RE.findall(text or "")
    word_count = len(words)
    sentences = [s for s in _SENTENCE_SPLIT_RE.split((text or "").strip()) if s]
    sentence_count = max(1, len(sentences)) if (text or "").strip() else 0

    low = (text or "").lower()
    hits: dict[str, int] = {}
    for term in _JARGON_TERMS:
        count = len(re.findall(rf"\b{re.escape(term)}\b", low))
        if count > 0:
            hits[term] = count

    total_hits = sum(hits.values())
    jargon_density = (total_hits / max(1, word_count)) * 100.0
    jargon_score = round(min(100.0, jargon_density * 12.0), 2)
    readability_score = round(max(0.0, 100.0 - jargon_score), 2)

    if jargon_score >= 45.0:
        verdict = "heavy_jargon"
    elif jargon_score >= 20.0:
        verdict = "moderate_jargon"
    else:
        verdict = "plain_human"

    return {
        "backend": "python_fallback",
        "jargon_score": jargon_score,
        "readability_score": readability_score,
        "jargon_hits": hits,
        "word_count": word_count,
        "sentence_count": sentence_count,
        "verdict": verdict,
    }


def score_text(text: str, *, prefer_native: bool = True) -> dict[str, Any]:
    """Score how jargon-heavy a piece of text is (Blood-first, Python fallback)."""
    if prefer_native:
        native = _try_native_humanizer("score", ["--input", "-"], stdin_text=text)
        if native is not None:
            if "jargon_score" not in native:
                if "human_clarity_score" in native:
                    native["jargon_score"] = round(
                        max(0.0, 100.0 - float(native["human_clarity_score"])), 2
                    )
                elif "jargon_density" in native:
                    native["jargon_score"] = round(
                        min(100.0, float(native["jargon_density"]) * 100.0), 2
                    )
                else:
                    native["jargon_score"] = _score_fallback(text)["jargon_score"]
            return native
    return _score_fallback(text)


def _resolve_openrouter_key() -> str | None:
    """Resolve OpenRouter API key from env or ``~/.fractalpus/secrets.json`` (no hardcoded paths)."""
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key:
        return env_key
    secrets_path = Path.home() / ".fractalpus" / "secrets.json"
    if secrets_path.is_file():
        try:
            data = json.loads(secrets_path.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                key = str(data.get("openrouter_api_key") or "").strip()
                if key:
                    return key
        except (OSError, json.JSONDecodeError):
            return None
    return None


def _call_openrouter_yin_yang(
    prompt: str,
    *,
    system_prompt: str,
    timeout_s: float = 20.0,
) -> str | None:
    """Call embedded OpenRouter ``deepseek/deepseek-v4.1-flash-1214`` (fail-open to None)."""
    api_key = _resolve_openrouter_key()
    if not api_key:
        return None
    payload = {
        "model": _OPENROUTER_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.4,
        "provider": {"sort": "price", "allow_fallbacks": True},
    }
    url = (os.environ.get("FRACTALPUS_OPENROUTER_URL") or _OPENROUTER_URL).strip()
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/josh-p-dev/Fractalpus",
            "X-Title": "Fractalpus",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        choices = body.get("choices") or []
        if choices and isinstance(choices[0], Mapping):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "").strip()
            return content or None
    except (OSError, urllib.error.URLError, ValueError, json.JSONDecodeError):
        return None
    return None


def get_metaphor_pack(
    metaphor: str = "kitchen",
    *,
    prefer_native: bool = True,
    deterministic: bool = False,
) -> dict[str, Any]:
    """Return the metaphor pack dictionary for ``kitchen``, ``pit_crew``, or ``organism``."""
    key = metaphor if metaphor in METAPHOR_PACKS else "kitchen"
    base: dict[str, Any] | None = None
    if prefer_native:
        base = _try_native_humanizer("metaphor", ["--metaphor", key])
    if base is None:
        pack = METAPHOR_PACKS[key]
        base = {
            "backend": "python_fallback",
            "metaphor": key,
            "title": pack["title"],
            "summary": pack["summary"],
            "glossary": dict(pack["glossary"]),
        }
    base["engine"] = _ENGINE_DETERMINISTIC
    if not deterministic:
        llm_summary = _call_openrouter_yin_yang(
            f"Write a vivid 1-sentence metaphor summary for '{key}' ({base['title']}).",
            system_prompt="You are a concise technical communicator.",
        )
        if llm_summary:
            base["summary"] = llm_summary
            base["engine"] = _ENGINE_YIN_YANG
    return base


def translate_text(
    text: str,
    *,
    metaphor: str = "kitchen",
    style: str = "warm_banter",
    prefer_native: bool = True,
    deterministic: bool = False,
) -> dict[str, Any]:
    """Translate engineering jargon into plain human language using a metaphor pack."""
    key = metaphor if metaphor in METAPHOR_PACKS else "kitchen"
    chosen_style = style if style in {"warm_banter", "executive_plain"} else "warm_banter"
    base: dict[str, Any] | None = None
    if prefer_native:
        base = _try_native_humanizer(
            "translate",
            ["--input", "-", "--metaphor", key, "--style", chosen_style],
            stdin_text=text,
        )
    if base is None:
        before = _score_fallback(text)
        glossary: dict[str, str] = METAPHOR_PACKS[key]["glossary"]
        translated = text or ""
        replacements: list[dict[str, str]] = []

        for term, human in sorted(glossary.items(), key=lambda kv: -len(kv[0])):
            pattern = re.compile(rf"\b{re.escape(term)}\b", re.IGNORECASE)
            if pattern.search(translated):
                translated = pattern.sub(human, translated)
                replacements.append({"from": term, "to": human})

        if chosen_style == "warm_banter" and translated.strip():
            translated = f"Think of it like a {METAPHOR_PACKS[key]['title'].lower()}: {translated.strip()}"
        elif chosen_style == "executive_plain" and translated.strip():
            translated = f"Plain takeaway: {translated.strip()}"

        after = _score_fallback(translated)
        base = {
            "backend": "python_fallback",
            "metaphor": key,
            "style": chosen_style,
            "original_jargon_score": before["jargon_score"],
            "translated_jargon_score": after["jargon_score"],
            "translated_text": translated,
            "replacements_applied": replacements,
        }

    base["engine"] = _ENGINE_DETERMINISTIC
    if not deterministic and (text or "").strip():
        llm_out = _call_openrouter_yin_yang(
            f"Rewrite this engineering text using a {key} metaphor in {chosen_style} style, "
            f"preserving the translated metaphor terms:\n\n{base['translated_text']}",
            system_prompt="You are a witty, clear technical communicator. Keep it accurate, jargon-free, and preserve metaphor terms.",
        )
        if llm_out:
            glossary = METAPHOR_PACKS[key]["glossary"]
            for term, human in sorted(glossary.items(), key=lambda kv: -len(kv[0])):
                llm_out = re.sub(rf"\b{re.escape(term)}\b", human, llm_out, flags=re.IGNORECASE)
            base["translated_text"] = llm_out
            base["translated_jargon_score"] = _score_fallback(llm_out)["jargon_score"]
            base["engine"] = _ENGINE_YIN_YANG
    return base


def build_dialogue(
    text: str,
    *,
    hosts: Sequence[str] = ("Maya", "Leo"),
    metaphor: str = "kitchen",
    prefer_native: bool = True,
    deterministic: bool = False,
) -> dict[str, Any]:
    """Convert technical text into a natural two-host conversational script."""
    host_list = [h.strip() for h in hosts if h and h.strip()] or ["Maya", "Leo"]
    if len(host_list) == 1:
        host_list.append("Leo" if host_list[0] != "Leo" else "Maya")
    host_a, host_b = host_list[0], host_list[1]
    key = metaphor if metaphor in METAPHOR_PACKS else "kitchen"

    base: dict[str, Any] | None = None
    if prefer_native:
        base = _try_native_humanizer(
            "dialogue",
            ["--input", "-", "--hosts", f"{host_a},{host_b}", "--metaphor", key],
            stdin_text=text,
        )
    if base is None:
        translated = translate_text(
            text, metaphor=key, style="executive_plain", prefer_native=False, deterministic=True
        )
        clean_body = translated["translated_text"].removeprefix("Plain takeaway:").strip()
        raw_sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(clean_body) if s.strip()]
        if not raw_sentences:
            raw_sentences = ["Let's walk through what changed in plain English."]

        turns: list[dict[str, str]] = []
        for idx, sentence in enumerate(raw_sentences):
            speaker = host_a if idx % 2 == 0 else host_b
            turns.append({"speaker": speaker, "text": sentence})

        md_lines = ["## Chapter 1: Plain-English Walkthrough", ""]
        for turn in turns:
            md_lines.append(f"**{turn['speaker']}:** {turn['text']}")
            md_lines.append("")

        base = {
            "backend": "python_fallback",
            "metaphor": key,
            "hosts": [host_a, host_b],
            "turns": turns,
            "markdown": "\n".join(md_lines).strip() + "\n",
        }

    base["engine"] = _ENGINE_DETERMINISTIC

    # Default-ON dyadic showrunner wiring: Maya = a_1, Leo = a_2 = +-+-+ (a_1 -> a_2 closure)
    from fractalpus.humanizer.dyadic_showrunner import (
        compile_host_personas,
        run_dyadic_showrunner_act,
    )

    host_personas = compile_host_personas(host_a, host_b)
    raw_turns = list(base.get("turns") or [])
    closed_turns, dyadic_receipt = run_dyadic_showrunner_act(
        raw_turns,
        source_text=text,
        host_a=host_a,
        host_b=host_b,
    )
    base["turns"] = closed_turns
    base["dyadic_personas"] = host_personas
    base["dyadic_receipt"] = dyadic_receipt.to_dict()
    base["final_responder"] = dyadic_receipt.final_responder
    base["a2_pole_code"] = dyadic_receipt.a2_pole_code

    md_lines = ["## Chapter 1: Plain-English Walkthrough", ""]
    for turn in closed_turns:
        md_lines.append(f"**{turn['speaker']}:** {turn['text']}")
        md_lines.append("")
    if "markdown" not in base or base.get("backend") == "python_fallback":
        base["markdown"] = "\n".join(md_lines).strip() + "\n"
    if not deterministic and (text or "").strip():
        llm_md = _call_openrouter_yin_yang(
            f"Turn this into lively two-host podcast banter between **{host_a}:** (a_1, MUST speak first) and "
            f"**{host_b}:** (a_2, MUST speak last and close every act) using a {key} metaphor:\n\n{base['markdown']}",
            system_prompt=(
                f"{host_personas['a1_prompt']}\n\n{host_personas['a2_prompt']}\n\n"
                "Return markdown with '## Chapter 1:' heading and '**Host:**' lines starting with "
                f"**{host_a}:** and ending with **{host_b}:**."
            ),
        )
        if llm_md:
            llm_speakers = [
                s.strip()
                for s in re.findall(r"^\*\*([^*:]+):\*\*", llm_md, flags=re.MULTILINE)
            ]
            if llm_speakers and llm_speakers[0] == host_a and llm_speakers[-1] == host_b:
                base["markdown"] = llm_md.strip() + "\n"
                base["engine"] = _ENGINE_YIN_YANG
    return base


def investigate_and_humanize(
    *,
    topic: str,
    source_text: str,
    repo_root: Path | str = ".",
    metaphor: str | None = None,
    audience: str = "exhausted_founder",
    deterministic: bool = False,
) -> dict[str, Any]:
    """Thin entrypoint to the standalone Sovereign Investigative Humanizer."""
    from fractalpus.humanizer.investigative_engine import (
        investigate_and_humanize as _run_investigative_humanize,
    )

    return _run_investigative_humanize(
        topic=topic,
        source_text=source_text,
        repo_root=repo_root,
        metaphor=metaphor,
        audience=audience,
        deterministic=deterministic,
    )


from fractalpus.humanizer.communication_profile import (
    CommunicationProfile,
    extract_locked_receipts,
    humanize_done_or_handoff,
    humanize_with_profile,
    load_communication_profile,
    verify_locked_receipts,
)
from fractalpus.humanizer.mission_control_narrator import MissionControlNarrationV1
from fractalpus.humanizer.mission_control_narrator import (
    narrate_mission_control as _narrate_mission_control,
)
from fractalpus.humanizer.mission_control_narrator import (
    redact_mission_text as _redact_mission_text,
)


def narrate_mission_control(
    snapshot: Mapping[str, Any] | None = None,
    *,
    merge_trains: Sequence[Mapping[str, Any]] | None = None,
    active_epics: Sequence[Mapping[str, Any]] | None = None,
    blockers: Sequence[Mapping[str, Any] | str] | None = None,
    title: str = "Mission Control",
    known_usernames: Sequence[str] = (),
) -> MissionControlNarrationV1:
    """Narrate multi-train PR merges, active epics, and blockers in plain English."""
    return _narrate_mission_control(
        snapshot,
        merge_trains=merge_trains,
        active_epics=active_epics,
        blockers=blockers,
        title=title,
        known_usernames=known_usernames,
    )


def redact_mission_text(
    value: Any,
    *,
    known_usernames: Sequence[str] = (),
) -> tuple[str, dict[str, int]]:
    """Redact secrets, host paths, emails, usernames, and raw UUIDs/CIDs."""
    return _redact_mission_text(value, known_usernames=known_usernames)


def project_context_for_consumer(
    raw_or_shards: Any,
    *,
    consumer_role: str = "builder_debug",
    max_bytes: int = 2048,
    available_shard_ids: Sequence[str] | None = None,
    required_couplings: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any] | None:
    """Removed context_membrane bridge (returns None)."""
    del raw_or_shards, consumer_role, max_bytes, available_shard_ids, required_couplings
    return None


__all__ = [
    "METAPHOR_PACKS",
    "CommunicationProfile",
    "MissionControlNarrationV1",
    "build_dialogue",
    "discover_native_binary",
    "extract_locked_receipts",
    "get_metaphor_pack",
    "humanize_done_or_handoff",
    "humanize_with_profile",
    "investigate_and_humanize",
    "load_communication_profile",
    "narrate_mission_control",
    "project_context_for_consumer",
    "redact_mission_text",
    "score_text",
    "translate_text",
    "verify_locked_receipts",
]
