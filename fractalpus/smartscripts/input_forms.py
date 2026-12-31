# cli-only-intentional: reason=ask_question form builder invoked via CLI and commands expiry=2027-06-30
"""Auto-generated Antigravity native ``ask_question`` input forms for SmartScripts.

Inspects a SmartScript's parameter schema from catalog JSON packs,
``smartscript.v2`` manifest dicts, list-style or JSON-Schema ``input_schema``
definitions, ``params`` dicts, matching ``skill_prefs`` onboarding schemas, or
``runtime.*_providers`` choice lists, and emits a validated Antigravity
``ask_question`` payload with persisted preference hydration.

Pure Python 3.10+ stdlib (reusing ``fractalpus.skill_prefs`` and
``fractalpus.smartscripts.pack_loader`` / ``library.registry``).
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.skill_prefs.schemas import (
    SKILL_SCHEMAS,
    SUPPORTED_SKILLS,
    get_skill_schema,
)
from fractalpus.skill_prefs.store import (
    SecretValueError,
    resolve_skill_config,
    validate_no_secrets,
)
from fractalpus.smartscripts.library.registry import (
    discover_library_packs,
    inspect_library_pack,
)
from fractalpus.smartscripts.pack_loader import load_declarative_pack

__all__ = [
    "RECOMMENDED_PREFIX",
    "build_input_form",
    "build_input_form_for_pack",
    "main",
    "validate_ask_question_payload",
]

RECOMMENDED_PREFIX = "(Recommended) "
_REQUIRED_QUESTION_KEYS = frozenset({"question", "options", "is_multi_select"})
_NUMBERED_OPTION_RE = re.compile(r"^\s*\d+[.)]\s+")
_SECRET_KEY_RE = re.compile(
    r"(?:^|[_-])("
    r"api[_-]?key|secret|token|password|passwd|credential|private[_-]?key|"
    r"auth[_-]?header|bearer|client[_-]?secret|access[_-]?key|webhook[_-]?url|"
    r"session[_-]?cookie|signing[_-]?key"
    r")(?:$|[_-])",
    re.IGNORECASE,
)

# Runtime list keys whose elements represent selectable provider/engine choices.
_RUNTIME_CHOICE_KEY_MAP: dict[str, tuple[str, str]] = {
    "tts_providers": ("tts_provider", "Which TTS provider should render audio?"),
    "providers": ("provider", "Which provider should be used?"),
    "models": ("model", "Which model should be used?"),
    "engines": ("engine", "Which engine should be used?"),
    "voices": ("voice", "Which voice should be used?"),
}

_PROVIDER_LABELS: dict[str, str] = {
    "auto": "Auto-detect best available",
    "kokoro_local": "Local Kokoro-82M GPU/CPU ($0)",
    "gemini_tts": "Cloud Gemini 3.8 Multi-Speaker TTS",
    "openai_tts": "Cloud OpenAI TTS",
    "elevenlabs_tts": "Cloud ElevenLabs",
    "os_native": "Local OS voice ($0, zero setup)",
    "script_only": "Script & show notes only — no audio",
}


def _strip_recommended(label: str) -> str:
    text = label.strip()
    while text.startswith(RECOMMENDED_PREFIX):
        text = text[len(RECOMMENDED_PREFIX) :].strip()
    if text.lower().startswith("(recommended)"):
        text = text[len("(recommended)") :].strip()
    return text


def _is_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key.strip()))


def _contains_secret_value(value: Any) -> bool:
    try:
        validate_no_secrets(value, path="input_form")
    except SecretValueError:
        return True
    return False


def _humanize_name(name: str) -> str:
    cleaned = name.replace("_", " ").replace("-", " ").strip()
    return cleaned if cleaned else name


def _format_choice_label(value: Any) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, str):
        key = value.strip()
        if key in _PROVIDER_LABELS:
            return _PROVIDER_LABELS[key]
        return key
    return str(value)


def _match_skill_name(script_id: str, explicit_skill: str | None = None) -> str | None:
    if explicit_skill is not None and explicit_skill.strip():
        return explicit_skill.strip().lower()

    normalized = script_id.strip().lower()
    if not normalized:
        return None
    if normalized in SKILL_SCHEMAS:
        return normalized

    # Longest matching supported skill prefix (e.g. "podcast-studio" -> "podcast").
    for skill in sorted(SUPPORTED_SKILLS, key=len, reverse=True):
        if normalized.startswith((f"{skill}-", f"{skill}_")):
            return skill
    return None


def _load_manifest(manifest_or_path: Mapping[str, Any] | str | Path) -> tuple[dict[str, Any], str]:
    if isinstance(manifest_or_path, Mapping):
        return copy.deepcopy(dict(manifest_or_path)), "manifest"

    if isinstance(manifest_or_path, Path):
        path = manifest_or_path
        if not path.is_file():
            raise FileNotFoundError(f"SmartScript manifest not found: {path}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError(f"SmartScript manifest root must be a JSON object: {path}")
        return raw, str(path)

    if isinstance(manifest_or_path, str):
        candidate = Path(manifest_or_path)
        if candidate.is_file():
            raw = json.loads(candidate.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise TypeError(f"SmartScript manifest root must be a JSON object: {candidate}")
            return raw, str(candidate)
        # Allow passing a pack id directly as a string.
        try:
            pack = load_declarative_pack(manifest_or_path)
            return pack, f"pack:{manifest_or_path}"
        except KeyError:
            spec = inspect_library_pack(manifest_or_path)
            return spec, f"registry:{manifest_or_path}"

    raise TypeError(
        f"Expected manifest dict, file Path, or pack id str; got {type(manifest_or_path).__name__}"
    )


def _promote_recommended(
    options: Sequence[str],
    value_map: dict[str, Any],
    preferred_value: Any,
    *,
    is_multi_select: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    """Strip existing markers, promote preferred value option(s) to index 0, re-prefix index 0."""
    stripped_options: list[str] = []
    stripped_map: dict[str, Any] = {}
    seen_lower: set[str] = set()

    for opt in options:
        clean = _strip_recommended(str(opt))
        if not clean or clean.lower() == "other":
            continue
        low = clean.lower()
        if low in seen_lower:
            continue
        seen_lower.add(low)
        stripped_options.append(clean)
        if opt in value_map:
            stripped_map[clean] = value_map[opt]
        elif clean in value_map:
            stripped_map[clean] = value_map[clean]
        else:
            stripped_map[clean] = clean

    if len(stripped_options) < 2:
        return [], {}

    promoted: list[str] = []
    remaining: list[str] = []

    if preferred_value is not None:
        wanted_values: list[Any]
        if is_multi_select and isinstance(preferred_value, (list, tuple, set)):
            wanted_values = list(preferred_value)
        else:
            wanted_values = [preferred_value]

        for opt in stripped_options:
            mapped = stripped_map.get(opt)
            if any(_values_equal(mapped, w) for w in wanted_values) or any(
                _values_equal(opt, w) for w in wanted_values
            ):
                promoted.append(opt)
            else:
                remaining.append(opt)

    ordered = promoted + remaining if promoted else stripped_options

    final_options: list[str] = []
    final_map: dict[str, Any] = {}
    for idx, opt in enumerate(ordered):
        labeled = f"{RECOMMENDED_PREFIX}{opt}" if idx == 0 else opt
        final_options.append(labeled)
        final_map[labeled] = stripped_map.get(opt, opt)

    return final_options, final_map


def _values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left is right
    if isinstance(left, str) and isinstance(right, str):
        return left.strip().lower() == right.strip().lower()
    return left == right


def _normalize_param_type(raw_type: Any) -> tuple[str, bool]:
    """Normalize a JSON Schema or SmartScript type declaration to ``(base_type, nullable)``."""
    if isinstance(raw_type, list):
        nullable = any(str(t).strip().lower() == "null" for t in raw_type)
        non_null = [str(t).strip().lower() for t in raw_type if str(t).strip().lower() != "null"]
        base = non_null[0] if non_null else "str"
        return base, nullable
    if isinstance(raw_type, str) and raw_type.strip():
        return raw_type.strip().lower(), False
    return "str", False


def _extract_param_specs(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized parameter specs from ``inputs``, ``input_schema``, or ``params``."""
    raw = manifest.get("input_schema")
    if raw is None:
        raw = manifest.get("inputs")
    if raw is None and isinstance(manifest.get("params"), Mapping):
        specs: list[dict[str, Any]] = []
        for name, default_val in manifest["params"].items():
            if not isinstance(name, str) or not name.strip():
                continue
            inferred_type = _infer_param_type(default_val)
            specs.append(
                {
                    "name": name.strip(),
                    "type": inferred_type,
                    "nullable": default_val is None,
                    "required": False,
                    "default": copy.deepcopy(default_val),
                    "description": "",
                    "choices": None,
                }
            )
        return specs

    specs = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            base_type, nullable = _normalize_param_type(item.get("param_type") or item.get("type"))
            choices = item.get("choices") or item.get("enum")
            if not choices and isinstance(item.get("items"), Mapping):
                choices = item["items"].get("enum") or item["items"].get("choices")
            spec: dict[str, Any] = {
                "name": name,
                "type": base_type,
                "nullable": nullable,
                "required": bool(item.get("required", False)),
                "description": str(item.get("description") or "").strip(),
                "choices": list(choices) if isinstance(choices, (list, tuple)) and choices else None,
            }
            if "default" in item:
                spec["default"] = copy.deepcopy(item["default"])
            specs.append(spec)
        return specs

    if isinstance(raw, Mapping):
        props = raw.get("properties")
        req_set = set(raw.get("required") or []) if isinstance(raw.get("required"), list) else set()
        if isinstance(props, Mapping):
            for name, prop in props.items():
                if not isinstance(name, str) or not name.strip():
                    continue
                prop_map = prop if isinstance(prop, Mapping) else {}
                base_type, nullable = _normalize_param_type(
                    prop_map.get("type") or prop_map.get("param_type")
                )
                choices = prop_map.get("enum") or prop_map.get("choices")
                if not choices and isinstance(prop_map.get("items"), Mapping):
                    choices = prop_map["items"].get("enum") or prop_map["items"].get("choices")
                spec = {
                    "name": name.strip(),
                    "type": base_type,
                    "nullable": nullable,
                    "required": name in req_set or bool(prop_map.get("required", False)),
                    "description": str(prop_map.get("description") or "").strip(),
                    "choices": (
                        list(choices) if isinstance(choices, (list, tuple)) and choices else None
                    ),
                }
                if "default" in prop_map:
                    spec["default"] = copy.deepcopy(prop_map["default"])
                specs.append(spec)
            return specs

    return []


def _infer_param_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dict"
    return "str"


def _build_question_for_param(
    spec: Mapping[str, Any],
    *,
    effective_value: Any,
    has_effective: bool,
) -> tuple[dict[str, Any], dict[str, Any], Any] | None:
    """Build a single Antigravity ``ask_question`` item from a normalized param spec."""
    name = str(spec["name"])
    param_type = str(spec.get("type") or "str").lower()
    description = str(spec.get("description") or "").strip()
    choices = spec.get("choices")
    default_val = spec.get("default")
    has_default = "default" in spec

    preferred = effective_value if has_effective else (default_val if has_default else None)
    human_name = _humanize_name(name)
    question_text = (
        description.rstrip(".") + "?"
        if description and len(description) <= 120
        else f"What value should be used for {human_name}?"
    )

    options: list[str] = []
    value_map: dict[str, Any] = {}
    is_multi_select = False

    if choices:
        is_multi_select = param_type in ("list", "array")
        for choice in choices:
            if _contains_secret_value(choice):
                continue
            label = _format_choice_label(choice)
            if not label or label.lower() == "other":
                continue
            options.append(label)
            value_map[label] = choice
        if not options:
            return None
        if len(options) == 1:
            fallback = "Skip / leave empty"
            options.append(fallback)
            value_map[fallback] = None
    elif param_type in ("bool", "boolean"):
        yes_label = "Yes"
        no_label = "No"
        if name == "dry_run":
            yes_label = "Yes — dry-run preview only (no mutations)"
            no_label = "No — execute live"
        options = [yes_label, no_label]
        value_map = {yes_label: True, no_label: False}
        if preferred is None:
            preferred = False
    elif param_type in ("int", "integer", "float", "number"):
        base_num = (
            preferred
            if isinstance(preferred, (int, float)) and not isinstance(preferred, bool)
            else (
                default_val
                if isinstance(default_val, (int, float)) and not isinstance(default_val, bool)
                else 1
            )
        )
        candidates: list[int | float] = [base_num]
        if isinstance(base_num, int):
            for factor in (0.5, 2):
                cand = max(1, round(base_num * factor))
                if cand not in candidates:
                    candidates.append(cand)
            if len(candidates) < 3 and base_num + 1 not in candidates:
                candidates.append(base_num + 1)
        else:
            for cand in (round(base_num * 0.5, 2), round(base_num * 2.0, 2)):
                if cand > 0 and cand not in candidates:
                    candidates.append(cand)
        for cand in candidates:
            label = str(cand)
            options.append(label)
            value_map[label] = cand
        preferred = base_num
    elif param_type in ("list", "array"):
        is_multi_select = False
        if isinstance(preferred, list) and preferred and not _contains_secret_value(preferred):
            joined = ", ".join(str(x) for x in preferred[:4])
            default_label = f"Use [{joined}]"
            options = [default_label, "Use all available items", "Skip / leave empty"]
            value_map = {
                default_label: list(preferred),
                "Use all available items": None,
                "Skip / leave empty": [],
            }
            preferred = list(preferred)
        else:
            options = ["Use all available items", "Skip / leave empty"]
            value_map = {
                "Use all available items": None,
                "Skip / leave empty": [],
            }
            preferred = None
    else:
        # String / nullable string / generic parameter.
        if name == "repo_root":
            cur_val = str(preferred) if isinstance(preferred, str) and preferred.strip() else "."
            default_label = (
                "Current repository (.)" if cur_val == "." else f"Use path: {cur_val}"
            )
            options = [default_label, "Specify a custom repository path"]
            value_map = {
                default_label: cur_val,
                "Specify a custom repository path": "__custom__",
            }
            preferred = cur_val
        elif name in ("base_ref", "head_ref"):
            refs = [
                str(preferred) if isinstance(preferred, str) and preferred.strip() else "",
                "origin/main",
                "HEAD",
                "main",
            ]
            seen_refs: set[str] = set()
            for ref in refs:
                if ref and ref not in seen_refs:
                    seen_refs.add(ref)
                    options.append(ref)
                    value_map[ref] = ref
            preferred = options[0]
        elif isinstance(preferred, str) and preferred.strip():
            default_label = preferred.strip()
            if _contains_secret_value(default_label):
                return None
            alt_label = "Leave empty / skip" if (spec.get("nullable") or not spec.get("required")) else "Provide a custom value"
            alt_val = None if alt_label == "Leave empty / skip" else "__custom__"
            options = [default_label, alt_label]
            value_map = {default_label: default_label, alt_label: alt_val}
        else:
            if spec.get("required"):
                options = ["Provide value via prompt", "Use current directory (.)"]
                value_map = {
                    "Provide value via prompt": "__custom__",
                    "Use current directory (.)": ".",
                }
            else:
                options = ["Leave empty / use automatic default", "Provide a custom value"]
                value_map = {
                    "Leave empty / use automatic default": "" if not spec.get("nullable") else None,
                    "Provide a custom value": "__custom__",
                }
                preferred = "" if not spec.get("nullable") else None

    if _contains_secret_value(question_text):
        return None

    final_options, final_map = _promote_recommended(
        options,
        value_map,
        preferred,
        is_multi_select=is_multi_select,
    )
    if len(final_options) < 2:
        return None

    question_item = {
        "question": question_text,
        "options": final_options,
        "is_multi_select": bool(is_multi_select),
    }
    return question_item, final_map, preferred


def _build_question_from_skill_schema(
    q_def: Mapping[str, Any],
    *,
    effective_value: Any,
    has_effective: bool,
) -> tuple[dict[str, Any], dict[str, Any], Any] | None:
    """Hydrate a ``skill_prefs.schemas`` question definition with persisted values."""
    q_text = str(q_def.get("question") or "").strip()
    raw_options = list(q_def.get("options") or [])
    raw_value_map = dict(q_def.get("value_map") or {})
    is_multi_select = bool(q_def.get("is_multi_select", False))
    if not q_text or len(raw_options) < 2:
        return None
    if _contains_secret_value(q_text) or _contains_secret_value(raw_options):
        return None

    preferred = effective_value if has_effective else None
    final_options, final_map = _promote_recommended(
        raw_options,
        raw_value_map,
        preferred,
        is_multi_select=is_multi_select,
    )
    if len(final_options) < 2:
        return None

    return (
        {
            "question": q_text,
            "options": final_options,
            "is_multi_select": is_multi_select,
        },
        final_map,
        preferred,
    )


def _extract_runtime_choice_specs(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Inspect ``manifest['runtime']`` for selectable provider/model lists."""
    runtime = manifest.get("runtime")
    if not isinstance(runtime, Mapping):
        return []
    specs: list[dict[str, Any]] = []
    for raw_key, values in runtime.items():
        if not isinstance(raw_key, str) or _is_secret_key(raw_key):
            continue
        if not isinstance(values, list) or len(values) < 2:
            continue
        if not all(isinstance(v, (str, int, float)) and not isinstance(v, bool) for v in values):
            continue
        if any(isinstance(v, str) and not v.strip() for v in values):
            continue
        if _contains_secret_value(values):
            continue
        if raw_key in _RUNTIME_CHOICE_KEY_MAP:
            param_name, desc = _RUNTIME_CHOICE_KEY_MAP[raw_key]
        else:
            param_name = raw_key.removesuffix("s")
            desc = f"Which {_humanize_name(param_name)} should be used?"
        specs.append(
            {
                "name": param_name,
                "type": "str",
                "nullable": False,
                "required": False,
                "default": values[0],
                "description": desc,
                "choices": list(values),
            }
        )
    return specs


def validate_ask_question_payload(payload: Any) -> list[str]:
    """Validate an Antigravity native ``ask_question`` form payload.

    Returns an empty list when valid, or a list of human-readable error strings.
    """
    errors: list[str] = []
    if not isinstance(payload, Mapping):
        return ["Payload must be a JSON object/dict."]

    for raw_key in payload:
        if isinstance(raw_key, str) and _is_secret_key(raw_key):
            errors.append(f"Payload contains forbidden secret-like key: {raw_key!r}.")

    questions = payload.get("questions")
    if not isinstance(questions, list):
        return [*errors, "Payload field 'questions' must be a list."]

    for idx, q in enumerate(questions):
        prefix = f"questions[{idx}]"
        if not isinstance(q, Mapping):
            errors.append(f"{prefix} must be a dict.")
            continue

        actual_keys = set(q.keys())
        if actual_keys != _REQUIRED_QUESTION_KEYS:
            missing = sorted(_REQUIRED_QUESTION_KEYS - actual_keys)
            extra = sorted(actual_keys - _REQUIRED_QUESTION_KEYS)
            if missing:
                errors.append(f"{prefix} missing required keys: {missing}.")
            if extra:
                errors.append(f"{prefix} contains unexpected keys: {extra}.")

        q_text = q.get("question")
        if not isinstance(q_text, str) or not q_text.strip():
            errors.append(f"{prefix}.question must be a non-empty string.")
        elif "\x00" in q_text or "\r" in q_text or "\n" in q_text:
            errors.append(f"{prefix}.question must not contain control characters.")
        elif _contains_secret_value(q_text):
            errors.append(f"{prefix}.question contains a secret-like value.")

        is_multi = q.get("is_multi_select")
        if not isinstance(is_multi, bool):
            errors.append(f"{prefix}.is_multi_select must be a bool.")

        options = q.get("options")
        if not isinstance(options, list):
            errors.append(f"{prefix}.options must be a list.")
            continue
        if len(options) < 2:
            errors.append(f"{prefix}.options must contain at least 2 options.")

        seen_norm: set[str] = set()
        for opt_idx, opt in enumerate(options):
            if not isinstance(opt, str) or not opt.strip():
                errors.append(f"{prefix}.options[{opt_idx}] must be a non-empty string.")
                continue
            if "\x00" in opt or "\r" in opt or "\n" in opt:
                errors.append(f"{prefix}.options[{opt_idx}] must not contain control characters.")
            if _contains_secret_value(opt):
                errors.append(f"{prefix}.options[{opt_idx}] contains a secret-like value.")
            if _NUMBERED_OPTION_RE.match(opt):
                errors.append(f"{prefix}.options[{opt_idx}] must be unnumbered: {opt!r}.")
            stripped = _strip_recommended(opt)
            if stripped.lower() == "other":
                errors.append(f"{prefix}.options[{opt_idx}] must not be 'Other'.")
            if opt_idx == 0:
                if not opt.startswith(RECOMMENDED_PREFIX):
                    errors.append(
                        f"{prefix}.options[0] must start with {RECOMMENDED_PREFIX!r}."
                    )
            else:
                if opt.startswith(RECOMMENDED_PREFIX):
                    errors.append(
                        f"{prefix}.options[{opt_idx}] must not have {RECOMMENDED_PREFIX!r}; "
                        "only option 0 may be recommended."
                    )
            norm = stripped.lower()
            if norm in seen_norm:
                errors.append(f"{prefix}.options[{opt_idx}] duplicates an earlier option: {opt!r}.")
            seen_norm.add(norm)

    return errors


def build_input_form(
    manifest_or_path: Mapping[str, Any] | str | Path,
    *,
    repo_root: str | Path | None = None,
    skill_name: str | None = None,
    prefs_overrides: Mapping[str, Any] | None = None,
    include_all_rounds: bool = False,
    global_prefs_path: str | Path | None = None,
    include_empty_confirm: bool = False,
) -> dict[str, Any]:
    """Generate a ready-to-render Antigravity ``ask_question`` form for a SmartScript.

    Hydrates persisted user preferences from ``skill_prefs`` (via
    :func:`fractalpus.skill_prefs.store.resolve_skill_config`) and promotes
    the active default or persisted option to index 0 with ``"(Recommended) "``.
    """
    manifest, source = _load_manifest(manifest_or_path)
    script_id = str(
        manifest.get("id") or manifest.get("skill_id") or Path(source).stem or "smartscript"
    ).strip()
    matched_skill = _match_skill_name(script_id, explicit_skill=skill_name)

    effective_config: dict[str, Any] = {}
    persisted_sources: dict[str, str] = {}
    resolved_skill_key = matched_skill or script_id.lower()

    if matched_skill or repo_root is not None or global_prefs_path is not None or prefs_overrides:
        resolved = resolve_skill_config(
            resolved_skill_key,
            repo_root=repo_root,
            explicit_overrides=dict(prefs_overrides) if prefs_overrides else None,
            global_path=global_prefs_path,
        )
        effective_config = dict(resolved.get("effective_config") or {})
        persisted_sources = dict(resolved.get("sources") or {})

    questions: list[dict[str, Any]] = []
    keys: list[str] = []
    defaults_out: dict[str, Any] = {}
    value_maps: dict[str, dict[str, Any]] = {}
    used_sources: dict[str, str] = {}
    emitted_keys: set[str] = set()

    def _record(
        key: str,
        q_item: dict[str, Any],
        v_map: dict[str, Any],
        default_val: Any,
        src_override: str | None = None,
    ) -> None:
        if key in emitted_keys or _is_secret_key(key):
            return
        emitted_keys.add(key)
        questions.append(q_item)
        keys.append(key)
        value_maps[key] = v_map
        if not _contains_secret_value(default_val):
            defaults_out[key] = copy.deepcopy(default_val)
        if key in persisted_sources:
            used_sources[key] = persisted_sources[key]
        elif src_override:
            used_sources[key] = src_override

    # 1. Explicit input schema / inputs / params from the manifest.
    param_specs = _extract_param_specs(manifest)
    for spec in param_specs:
        key = str(spec["name"])
        if _is_secret_key(key):
            continue
        has_eff = key in effective_config and effective_config[key] is not None
        eff_val = effective_config.get(key)
        if has_eff and _contains_secret_value(eff_val):
            has_eff = False
            eff_val = None
        built = _build_question_for_param(spec, effective_value=eff_val, has_effective=has_eff)
        if built is None:
            continue
        q_item, v_map, chosen_default = built
        _record(key, q_item, v_map, chosen_default, src_override="manifest")

    # 2. Matching skill_prefs schema questions when manifest has no explicit inputs
    #    (or when caller explicitly passes skill_name).
    skill_schema_defs: dict[str, Mapping[str, Any]] = {}
    if matched_skill and matched_skill in SKILL_SCHEMAS:
        schema = get_skill_schema(matched_skill)
        rounds = schema.get("rounds") or []
        for rnd in rounds:
            for q_def in rnd.get("questions") or []:
                q_key = str(q_def.get("key") or "").strip()
                if q_key:
                    skill_schema_defs[q_key] = q_def

        if not param_specs or skill_name is not None:
            selected_rounds = rounds if include_all_rounds else rounds[:1]
            for rnd in selected_rounds:
                for q_def in rnd.get("questions") or []:
                    q_key = str(q_def.get("key") or "").strip()
                    if not q_key or q_key in emitted_keys or _is_secret_key(q_key):
                        continue
                    has_eff = q_key in effective_config and effective_config[q_key] is not None
                    eff_val = effective_config.get(q_key)
                    if has_eff and _contains_secret_value(eff_val):
                        has_eff = False
                        eff_val = None
                    built = _build_question_from_skill_schema(
                        q_def, effective_value=eff_val, has_effective=has_eff
                    )
                    if built is None:
                        continue
                    q_item, v_map, chosen_default = built
                    _record(q_key, q_item, v_map, chosen_default, src_override="skill_prefs_default")

    # 3. Runtime provider/choice lists (e.g. podcast-studio runtime.tts_providers).
    for r_spec in _extract_runtime_choice_specs(manifest):
        r_key = str(r_spec["name"])
        if r_key in emitted_keys or _is_secret_key(r_key):
            continue
        has_eff = r_key in effective_config and effective_config[r_key] is not None
        eff_val = effective_config.get(r_key)
        if has_eff and _contains_secret_value(eff_val):
            has_eff = False
            eff_val = None

        built = None
        if r_key in skill_schema_defs:
            built = _build_question_from_skill_schema(
                skill_schema_defs[r_key], effective_value=eff_val, has_effective=has_eff
            )
        if built is None:
            built = _build_question_for_param(r_spec, effective_value=eff_val, has_effective=has_eff)
        if built is None:
            continue
        q_item, v_map, chosen_default = built
        _record(r_key, q_item, v_map, chosen_default, src_override="runtime")

    # 4. Optional confirmation question for zero-input packs.
    if not questions and include_empty_confirm:
        yes_opt = f"{RECOMMENDED_PREFIX}Yes — run with defaults"
        no_opt = "No — cancel"
        _record(
            "confirm_run",
            {
                "question": f"Run {script_id} now with default settings?",
                "options": [yes_opt, no_opt],
                "is_multi_select": False,
            },
            {yes_opt: True, no_opt: False},
            True,
            src_override="default",
        )

    payload: dict[str, Any] = {
        "script_id": script_id,
        "source": source,
        "questions": questions,
        "metadata": {
            "keys": keys,
            "defaults": defaults_out,
            "persisted_sources": used_sources,
            "value_maps": value_maps,
        },
    }
    return payload


def _candidate_local_packs_dirs(repo_root: str | Path | None = None) -> list[Path]:
    """Return existing local ``smartscripts/packs`` directories to check before installed wheels."""
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(Path(repo_root) / "smartscripts" / "packs")
    candidates.append(Path.cwd() / "smartscripts" / "packs")
    candidates.append(Path(__file__).resolve().parents[2] / "smartscripts" / "packs")
    result: list[Path] = []
    seen: set[Path] = set()
    for c in candidates:
        resolved = c.resolve()
        if resolved not in seen and resolved.is_dir():
            seen.add(resolved)
            result.append(resolved)
    return result


def build_input_form_for_pack(
    pack_id: str,
    *,
    repo_root: str | Path | None = None,
    skill_name: str | None = None,
    prefs_overrides: Mapping[str, Any] | None = None,
    include_all_rounds: bool = False,
    global_prefs_path: str | Path | None = None,
    include_empty_confirm: bool = False,
    packs_dir: str | Path | None = None,
    library_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Load a pack by id from ``smartscripts/packs`` or library registry and build its form."""
    manifest: dict[str, Any] | None = None
    source = f"pack:{pack_id}"

    search_dirs: list[str | Path] = []
    if packs_dir is not None:
        search_dirs.append(packs_dir)
    elif library_dir is None:
        search_dirs.extend(_candidate_local_packs_dirs(repo_root))

    if packs_dir is not None or library_dir is not None:
        packs = discover_library_packs(packs_dir=packs_dir, library_dir=library_dir)
        match = next((p for p in packs if p["id"] == pack_id), None)
        if match is None:
            raise KeyError(f"Unknown SmartScript pack: {pack_id!r}")
        manifest_path = match.get("manifest_path")
        if manifest_path and Path(manifest_path).is_file():
            raw = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                manifest = raw
                source = str(manifest_path)
        if manifest is None:
            manifest = match
            source = f"registry:{pack_id}"
    else:
        for local_dir in search_dirs:
            packs = discover_library_packs(packs_dir=local_dir)
            match = next((p for p in packs if p["id"] == pack_id), None)
            if match is None:
                continue
            manifest_path = match.get("manifest_path")
            if manifest_path and Path(manifest_path).is_file():
                raw = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    manifest = raw
                    source = str(manifest_path)
                    break
            manifest = match
            source = f"registry:{pack_id}"
            break
        if manifest is None:
            try:
                manifest = load_declarative_pack(pack_id)
                source = f"pack:{pack_id}"
            except KeyError:
                manifest = inspect_library_pack(pack_id)
                source = f"registry:{pack_id}"

    result = build_input_form(
        manifest,
        repo_root=repo_root,
        skill_name=skill_name,
        prefs_overrides=prefs_overrides,
        include_all_rounds=include_all_rounds,
        global_prefs_path=global_prefs_path,
        include_empty_confirm=include_empty_confirm,
    )
    result["source"] = source
    return result


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint: ``python -m fractalpus.smartscripts.input_forms <pack_id_or_path>``."""
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.smartscripts.input_forms",
        description="Generate an Antigravity native ask_question input form for a SmartScript pack.",
    )
    parser.add_argument(
        "target",
        help="SmartScript pack id or path to a *.smartscript.json manifest file.",
    )
    parser.add_argument("--repo-root", default=None, help="Repository root for .ops/skill_prefs.json.")
    parser.add_argument("--skill", default=None, help="Explicit skill_prefs schema name to match.")
    parser.add_argument(
        "--all-rounds",
        action="store_true",
        help="Include all onboarding rounds when hydrating from a skill_prefs schema.",
    )
    parser.add_argument(
        "--include-empty-confirm",
        action="store_true",
        help="Emit a confirmation question for zero-input packs.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit compact/machine-readable JSON (default output is pretty JSON).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    target_path = Path(args.target)
    try:
        if target_path.is_file():
            payload = build_input_form(
                target_path,
                repo_root=args.repo_root,
                skill_name=args.skill,
                include_all_rounds=args.all_rounds,
                include_empty_confirm=args.include_empty_confirm,
            )
        else:
            payload = build_input_form_for_pack(
                args.target,
                repo_root=args.repo_root,
                skill_name=args.skill,
                include_all_rounds=args.all_rounds,
                include_empty_confirm=args.include_empty_confirm,
            )
    except (FileNotFoundError, KeyError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    errors = validate_ask_question_payload(payload)
    if errors:
        print(f"validation failed: {errors}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
