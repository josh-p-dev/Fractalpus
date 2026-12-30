"""Natural-language prompt -> typed skill configuration compiler (S0 deterministic + opt-in S2)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from fractalpus.skill_prefs.schemas import LENGTH_PRESET_BOUNDS, default_hosts_for_count
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SKILL_ROUTE_S0_ENV_VAR = "FRACTALPUS_SKILL_ROUTE_S0_BIN"
_SKILL_ROUTE_S0_TIMEOUT_SEC = 5.0


def find_skill_route_s0_binary() -> Path | None:
    """Locate the Pure-Blood S0 ``skill_route_s0`` binary, or None if unavailable/disabled."""
    if SKILL_ROUTE_S0_ENV_VAR in os.environ:
        raw_env = os.environ.get(SKILL_ROUTE_S0_ENV_VAR, "").strip()
        if not raw_env:
            return None
        candidate = Path(raw_env).expanduser()
        return candidate if candidate.is_file() else None

    exe_names = (
        ("skill_route_s0.exe", "skill_route_s0")
        if sys.platform == "win32"
        else ("skill_route_s0",)
    )
    repo_root = Path(__file__).resolve().parents[2]
    roots: list[Path] = [repo_root]
    cwd = Path.cwd()
    if cwd != repo_root:
        roots.append(cwd)

    rel_dirs = (
        Path("fractalpus-native") / "skill_route_s0" / "target",
        Path("fractalpus-native") / "skill_route_s0" / "target" / "release",
        Path("fractalpus-native") / "skill_route_s0" / "target" / "debug",
    )
    for root in roots:
        for rel_dir in rel_dirs:
            for name in exe_names:
                candidate = root / rel_dir / name
                if candidate.is_file():
                    return candidate
    return None


def _invoke_skill_route_s0(cmd: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Invoke ``skill_route_s0 <cmd>`` with JSON stdin and parse JSON stdout.

    Returns ``None`` if the binary is unavailable, exits non-zero, times out,
    or emits invalid JSON.
    """
    binary = find_skill_route_s0_binary()
    if binary is None:
        return None
    try:
        proc = subprocess.run(
            [str(binary), cmd],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=_SKILL_ROUTE_S0_TIMEOUT_SEC,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        parsed = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        return None
    return parsed

_WORD_TO_INT: dict[str, int] = {
    "one": 1,
    "solo": 1,
    "single": 1,
    "two": 2,
    "duo": 2,
    "three": 3,
    "trio": 3,
    "four": 4,
    "quad": 4,
    "five": 5,
}

_PERSIST_RE = re.compile(
    r"\b(save\s+(?:this\s+|that\s+)?as\s+(?:my\s+)?default|"
    r"make\s+(?:this|that)\s+(?:my\s+)?default|"
    r"remember\s+(?:this|these)|"
    r"persist\s+(?:this|these)|"
    r"permanently|"
    r"always\s+use\s+this)\b",
    re.IGNORECASE,
)

_GLOBAL_SCOPE_RE = re.compile(
    r"\b(globally|global\s+default|all\s+my\s+repos|every\s+repo|across\s+repos)\b",
    re.IGNORECASE,
)

_REPO_SCOPE_RE = re.compile(
    r"\b(for\s+this\s+repo(?:sitory)?|repo[- ]local|in\s+this\s+repo(?:sitory)?)\b",
    re.IGNORECASE,
)

_RECONFIGURE_RE = re.compile(
    r"\b(reconfigure|change\s+(?:my\s+)?(?:settings|defaults|preferences|prefs)|"
    r"reset\s+(?:my\s+)?(?:settings|defaults|preferences|prefs)|"
    r"update\s+(?:my\s+)?(?:settings|defaults|preferences|prefs))\b",
    re.IGNORECASE,
)


def _extract_podcast_overrides(prompt: str, matched: list[str]) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    text = prompt.strip()
    lower = text.lower()

    # 1. Explicit host names: "hosts Maya, Leo, and Nova" / "hosted by Maya and Leo"
    hosts_match = re.search(
        r"\b(?:hosts?|hosted\s+by|featuring)\s*[:=]?\s*"
        r"([A-Z][a-zA-Z0-9_-]*(?:\s*(?:,\s*and\b|,|&|\band\b)\s*[A-Z][a-zA-Z0-9_-]*)+)",
        text,
    )
    if hosts_match:
        raw_names = hosts_match.group(1)
        parts = [
            p.strip()
            for p in re.split(r"\s*(?:,\s*and\b|,|&|\band\b)\s*", raw_names)
            if p.strip()
        ]
        if parts:
            overrides["hosts"] = parts
            matched.append(f"hosts={parts}")

    # 2. Host count
    count_found: int | None = None
    if re.search(r"\b(solo\s+voice\s+memo|solo\s+episode|solo\s+host|1[- ]host|one[- ]host)\b", lower):
        count_found = 1
    else:
        m_num = re.search(r"\b([1-5])\s*[- ]?\s*(?:hosts?|speakers?|panelists?|person\s+panel)\b", lower)
        if m_num:
            count_found = int(m_num.group(1))
        else:
            m_word = re.search(
                r"\b(solo|single|one|two|duo|three|trio|four|quad|five)\s*[- ]?\s*"
                r"(?:hosts?|speakers?|panel|roundtable|banter)?\b",
                lower,
            )
            if m_word:
                word = m_word.group(1)
                if word in ("solo", "duo", "trio", "quad") or re.search(
                    rf"\b{word}\s*[- ]?\s*(?:hosts?|speakers?|panel|roundtable)\b", lower
                ):
                    count_found = _WORD_TO_INT[word]

    if count_found is not None:
        overrides["host_count"] = count_found
        matched.append(f"host_count={count_found}")
        if "hosts" not in overrides:
            overrides["hosts"] = default_hosts_for_count(count_found)
    elif "hosts" in overrides:
        overrides["host_count"] = len(overrides["hosts"])
        matched.append(f"host_count={len(overrides['hosts'])} (from hosts)")

    # 3. Duration bounds & length presets
    range_match = re.search(
        r"\b(\d{1,3})\s*(?:-|to|–)\s*(\d{1,3})\s*(?:min(?:ute)?s?)\b",
        lower,
    )
    single_min_match = re.search(
        r"\b(\d{1,3})\s*[- ]?\s*min(?:ute)?s?\b",
        lower,
    )
    if range_match:
        lo, hi = int(range_match.group(1)), int(range_match.group(2))
        if lo > hi:
            lo, hi = hi, lo
        overrides["min_minutes"] = lo
        overrides["max_minutes"] = hi
        overrides["length_preset"] = "custom"
        matched.append(f"duration={lo}-{hi}m")
    elif single_min_match:
        target = int(single_min_match.group(1))
        lo = max(1, target - 1)
        hi = target + 1
        overrides["min_minutes"] = lo
        overrides["max_minutes"] = hi
        overrides["length_preset"] = "quick_memo" if target <= 5 else "custom"
        matched.append(f"duration=~{target}m ({lo}-{hi}m)")
    elif re.search(r"\b(quick\s+(?:voice\s+)?memo|short\s+memo)\b", lower):
        lo, hi = LENGTH_PRESET_BOUNDS["quick_memo"]
        overrides["length_preset"] = "quick_memo"
        overrides["min_minutes"] = lo
        overrides["max_minutes"] = hi
        matched.append("length_preset=quick_memo")
    elif re.search(r"\bcommute\b", lower):
        lo, hi = LENGTH_PRESET_BOUNDS["commute"]
        overrides["length_preset"] = "commute"
        overrides["min_minutes"] = lo
        overrides["max_minutes"] = hi
        matched.append("length_preset=commute")
    elif re.search(r"\bmarathon\b", lower):
        lo, hi = LENGTH_PRESET_BOUNDS["marathon"]
        overrides["length_preset"] = "marathon"
        overrides["min_minutes"] = lo
        overrides["max_minutes"] = hi
        matched.append("length_preset=marathon")
    elif re.search(r"\bdeep\s*[- ]?dive\b", lower) and "skeptical" not in lower:
        lo, hi = LENGTH_PRESET_BOUNDS["deep_dive"]
        overrides["length_preset"] = "deep_dive"
        overrides["min_minutes"] = lo
        overrides["max_minutes"] = hi
        matched.append("length_preset=deep_dive")

    # 4. Tone
    if re.search(r"\b(brutal\s+honesty|roast|unfiltered\s+roast)\b", lower):
        overrides["tone"] = "brutal_honesty"
        matched.append("tone=brutal_honesty")
    elif re.search(r"\b(executive|briefing|exec\s+brief)\b", lower):
        overrides["tone"] = "executive_brief"
        matched.append("tone=executive_brief")
    elif re.search(r"\bskeptical\b", lower):
        overrides["tone"] = "skeptical_deep_dive"
        matched.append("tone=skeptical_deep_dive")
    elif re.search(r"\b(calm|late[- ]night|chill|relaxed)\b", lower):
        overrides["tone"] = "calm_walk"
        matched.append("tone=calm_walk")
    elif re.search(r"\bbanter\b", lower):
        overrides["tone"] = "sharp_banter"
        matched.append("tone=sharp_banter")

    # 5. Technical level
    if re.search(r"\b(non[- ]technical|founder|eli5|big[- ]picture)\b", lower):
        overrides["technical_level"] = "founder"
        matched.append("technical_level=founder")
    elif re.search(r"\b(deep\s+systems|code[- ]level|internals|low[- ]level)\b", lower):
        overrides["technical_level"] = "deep_systems"
        matched.append("technical_level=deep_systems")
    elif re.search(r"\b(staff\s+engineer|senior\s+engineer|staff[- ]level)\b", lower):
        overrides["technical_level"] = "staff_engineer"
        matched.append("technical_level=staff_engineer")
    elif re.search(r"\bmixed\b", lower):
        overrides["technical_level"] = "mixed"
        matched.append("technical_level=mixed")

    # 6. Scope & freeform topic
    if re.search(r"\b(git\s+log|last\s+week|recent\s+commits|recent\s+prs|commits\s+and\s+prs)\b", lower):
        overrides["scope"] = "recent_git"
        matched.append("scope=recent_git")
    elif re.search(r"\b(whole\s+repo|entire\s+repo|architecture|repo\s+walkthrough)\b", lower):
        overrides["scope"] = "repo_walkthrough"
        matched.append("scope=repo_walkthrough")
    elif re.search(r"\b(swarm|wave\s+recap|latest\s+wave|session\s+recap)\b", lower):
        overrides["scope"] = "swarm_recap"
        matched.append("scope=swarm_recap")

    topic_match = re.search(
        r"\b(?:about|covering|focusing\s+on|on\s+(?=PR\s*#\d+|issue\s*#\d+|the\s+))\s+"
        r"([^,.;\n]+)",
        text,
        re.IGNORECASE,
    )
    if topic_match:
        topic_val = topic_match.group(1).strip()
        # Trim trailing persistence clauses from topic
        topic_val = re.split(
            r"\b(?:and\s+)?(?:save\s+as|make\s+that|remember\s+this|globally|for\s+this\s+repo|using\s+(?:gemini|kokoro|openai|elevenlabs|os\s+voice))\b",
            topic_val,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" .,-")
        if topic_val:
            overrides["topic"] = topic_val
            if "scope" not in overrides:
                overrides["scope"] = "specific_topic"
            matched.append(f"topic={topic_val!r}")

    # 7. TTS provider
    if re.search(r"\b(gemini\s+tts|cloud\s+gemini|gemini\s+voice)\b", lower):
        overrides["tts_provider"] = "gemini_tts"
        matched.append("tts_provider=gemini_tts")
    elif re.search(r"\b(local\s+kokoro|kokoro|\bgpu\s+tts\b|\bgpu\b)\b", lower):
        overrides["tts_provider"] = "kokoro_local"
        matched.append("tts_provider=kokoro_local")
    elif re.search(r"\b(openai\s+tts|openai\s+voice|\bopenai\b)\b", lower):
        overrides["tts_provider"] = "openai_tts"
        matched.append("tts_provider=openai_tts")
    elif re.search(r"\belevenlabs\b", lower):
        overrides["tts_provider"] = "elevenlabs_tts"
        matched.append("tts_provider=elevenlabs_tts")
    elif re.search(r"\b(os\s+voice|os\s+native|system\s+voice)\b", lower):
        overrides["tts_provider"] = "os_native"
        matched.append("tts_provider=os_native")
    elif re.search(r"\b(script\s+only|no\s+audio|text\s+only)\b", lower):
        overrides["tts_provider"] = "script_only"
        matched.append("tts_provider=script_only")

    # 8. Metaphor pack
    if re.search(r"\b(no\s+metaphors?|literal\s+only)\b", lower):
        overrides["metaphor_pack"] = "none"
        matched.append("metaphor_pack=none")
    elif re.search(r"\bkitchen\b", lower):
        overrides["metaphor_pack"] = "kitchen"
        matched.append("metaphor_pack=kitchen")
    elif re.search(r"\bpit\s*[- ]?crew\b", lower):
        overrides["metaphor_pack"] = "pit_crew"
        matched.append("metaphor_pack=pit_crew")
    elif re.search(r"\borganism\b", lower):
        overrides["metaphor_pack"] = "organism"
        matched.append("metaphor_pack=organism")

    return overrides


def _extract_generic_skill_overrides(skill: str, prompt: str, matched: list[str]) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    lower = prompt.lower()

    if skill == "init-org":
        for profile in ("ultra-aggro", "careful", "balanced", "high"):
            if re.search(rf"\b{re.escape(profile)}\b", lower):
                overrides["autonomy_profile"] = profile
                matched.append(f"autonomy_profile={profile}")
                break
    elif skill == "status":
        if re.search(r"\bjson\b", lower):
            overrides["detail_level"] = "json_only"
            matched.append("detail_level=json_only")
        elif re.search(r"\bdetailed\b", lower):
            overrides["detail_level"] = "detailed_diagnostics"
            matched.append("detail_level=detailed_diagnostics")
    elif skill == "upgrade":
        if re.search(r"\blocal\s+main\b", lower):
            overrides["upgrade_source"] = "local_main"
            matched.append("upgrade_source=local_main")
        elif re.search(r"\btrack\s+main\b", lower):
            overrides["upgrade_source"] = "track_main"
            matched.append("upgrade_source=track_main")
    elif skill == "ghost_hands" and re.search(r"\bbrowser[- ]only\b", lower):
        overrides["desktop_isolation"] = "browser_only"
        matched.append("desktop_isolation=browser_only")

    return overrides


def _try_s2_openrouter_parse(skill: str, prompt: str) -> dict[str, Any] | None:
    """Optional opt-in S2 parser via OpenRouter :floor. Fail-open (returns None on any error)."""
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        return None
    body = {
        "model": "deepseek/deepseek-v3.2:floor",
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": (
                    f"Extract typed configuration overrides for Fractalpus skill '{skill}' "
                    "as a flat JSON object of overrides only. Return {} if none."
                ),
            },
            {"role": "user", "content": prompt},
        ],
    }
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        content = payload["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        return parsed if isinstance(parsed, dict) else None
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError, OSError):
        return None


def _parse_nl_overrides_python(skill_key: str, text: str) -> dict[str, Any]:
    """Pure-Python deterministic S0 NL parser fallback."""
    matched: list[str] = []

    if skill_key == "podcast":
        overrides = _extract_podcast_overrides(text, matched)
    else:
        overrides = _extract_generic_skill_overrides(skill_key, text, matched)

    persist_requested = bool(_PERSIST_RE.search(text))
    persist_scope: str | None = None
    if _GLOBAL_SCOPE_RE.search(text):
        persist_scope = "global"
        persist_requested = True
        matched.append("persist_scope=global")
    elif _REPO_SCOPE_RE.search(text):
        persist_scope = "repo"
        matched.append("persist_scope=repo")

    if persist_requested and persist_scope is None:
        persist_scope = "repo"
    if persist_requested:
        matched.append("persist_requested=True")

    reconfigure_requested = bool(_RECONFIGURE_RE.search(text))
    if reconfigure_requested:
        matched.append("reconfigure_requested=True")

    return {
        "skill": skill_key,
        "overrides": overrides,
        "persist_requested": persist_requested,
        "persist_scope": persist_scope,
        "reconfigure_requested": reconfigure_requested,
        "matched_signals": matched,
        "backend": "python_fallback",
    }


def _normalize_native_parse_result(
    skill_key: str,
    native_data: dict[str, Any],
) -> dict[str, Any] | None:
    """Validate and normalize ``skill_route_s0 parse-nl`` JSON output."""
    raw_overrides = native_data.get("overrides")
    if not isinstance(raw_overrides, dict):
        return None

    overrides: dict[str, Any] = dict(raw_overrides)
    if skill_key == "podcast":
        if "host_count" in overrides and "hosts" not in overrides:
            try:
                overrides["hosts"] = default_hosts_for_count(int(overrides["host_count"]))
            except (TypeError, ValueError):
                pass
        elif (
            "hosts" in overrides
            and "host_count" not in overrides
            and isinstance(overrides["hosts"], list)
        ):
            overrides["host_count"] = len(overrides["hosts"])

    raw_scope = native_data.get("persist_scope")
    persist_scope: str | None
    if isinstance(raw_scope, str) and raw_scope.strip() in ("global", "repo"):
        persist_scope = raw_scope.strip()
    else:
        persist_scope = None

    persist_requested = bool(native_data.get("persist_requested", False))
    if persist_scope == "global":
        persist_requested = True
    if persist_requested and persist_scope is None:
        persist_scope = "repo"

    reconfigure_requested = bool(native_data.get("reconfigure_requested", False))
    raw_signals = native_data.get("matched_signals")
    matched = [str(item) for item in raw_signals] if isinstance(raw_signals, list) else []

    return {
        "skill": skill_key,
        "overrides": overrides,
        "persist_requested": persist_requested,
        "persist_scope": persist_scope,
        "reconfigure_requested": reconfigure_requested,
        "matched_signals": matched,
        "backend": "blood_native",
    }


def parse_nl_overrides(
    skill: str,
    prompt: str,
    *,
    use_s2: bool = False,
) -> dict[str, Any]:
    """Compile a natural-language user prompt into typed skill config overrides."""
    skill_key = skill.strip().lower()
    text = (prompt or "").strip()

    result: dict[str, Any] | None = None
    native_data = _invoke_skill_route_s0("parse-nl", {"skill": skill_key, "prompt": text})
    if native_data is not None:
        result = _normalize_native_parse_result(skill_key, native_data)

    if result is None:
        result = _parse_nl_overrides_python(skill_key, text)

    overrides = result["overrides"]
    matched = result["matched_signals"]
    parser_tier = "S0"
    if use_s2:
        s2_result = _try_s2_openrouter_parse(skill_key, text)
        if s2_result:
            for k, v in s2_result.items():
                if k not in overrides and v is not None:
                    overrides[k] = v
            parser_tier = "S2"
            matched.append("s2_merged=True")

    return {
        "skill": result["skill"],
        "overrides": overrides,
        "persist_requested": result["persist_requested"],
        "persist_scope": result["persist_scope"],
        "reconfigure_requested": result["reconfigure_requested"],
        "parser_tier": parser_tier,
        "matched_signals": matched,
        "backend": result["backend"],
    }
