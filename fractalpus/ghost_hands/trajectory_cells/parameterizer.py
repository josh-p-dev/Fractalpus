"""Trajectory parameterization cell for SmartScript v2 compilation.

Extracts reusable non-secret parameters, preserves runtime-only ``{{secret_*}}``
placeholders, parameterizes dynamic URL query/path segments, and detects
repeated values across steps.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fractalpus.ghost_hands.trajectory_cells.base import (
    CellContext,
    TrajectoryCell,
    register_trajectory_cell,
)
from fractalpus.ghost_hands.trajectory_recorder import (
    TrajectoryRecord,
    redact_trajectory_record,
)

_SECRET_PLACEHOLDER_RE = re.compile(r"^\{\{\s*(secret_[a-zA-Z0-9_]+)\s*\}\}$")
_EXACT_PLACEHOLDER_RE = re.compile(r"^\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}$")
_REDACTED_PLACEHOLDER_RE = re.compile(r"^\[REDACTED_[A-Z0-9_]+\]$")
_SECRET_KEY_RE = re.compile(
    r"(?:password|passwd|pwd|passphrase|secret|token|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|ssh[_-]?key|cookie|set[_-]?cookie|authorization|"
    r"bearer|jwt|credential|auth[_-]?code|otp|totp|mfa|cvv|cvc|pin|ssn)",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_TOKEN_SEG_RE = re.compile(r"^[A-Za-z0-9_-]{16,}$")
_INT_SEG_RE = re.compile(r"^\d+$")
_URL_ACTIONS: frozenset[str] = frozenset({"navigate", "goto", "open", "visit", "load_url"})


def _slugify(value: str, fallback: str = "param") -> str:
    slug = re.sub(r"[^a-z0-9_]+", "_", str(value).strip().lower())
    slug = re.sub(r"_+", "_", slug).strip("_")
    return slug or fallback


def _is_secret_key(name: str) -> bool:
    return bool(name and _SECRET_KEY_RE.search(name))


def _normalize_secret_name(name: str) -> str:
    base = _slugify(name, fallback="value")
    while base.startswith("secret_"):
        base = base[len("secret_") :]
    return f"secret_{base or 'value'}"


def _is_dynamic_path_segment(segment: str) -> bool:
    if not segment:
        return False
    if _EXACT_PLACEHOLDER_RE.match(segment):
        return False
    if _INT_SEG_RE.match(segment) or _UUID_RE.match(segment):
        return True
    return bool(_TOKEN_SEG_RE.match(segment) and any(ch.isdigit() for ch in segment))


@dataclass
class ParameterSpec:
    """Metadata describing a single parameterized input slot."""

    name: str
    param_type: str = "string"
    required: bool = True
    default: Any = None
    secret: bool = False
    runtime_only: bool = False
    occurrences: int = 1
    source_steps: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.param_type,
            "required": bool(self.required),
            "default": None if self.secret else self.default,
            "secret": bool(self.secret),
            "runtime_only": bool(self.runtime_only),
            "occurrences": int(self.occurrences),
            "source_steps": list(self.source_steps),
        }


def infer_param_type(value: Any, *, key_name: str = "", is_secret: bool = False) -> str:
    """Infer a parameter type label for a trajectory value."""
    if is_secret or _is_secret_key(key_name):
        return "secret"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int) and not isinstance(value, bool):
        return "integer"
    if isinstance(value, str):
        text = value.strip()
        if _SECRET_PLACEHOLDER_RE.match(text) or _REDACTED_PLACEHOLDER_RE.match(text):
            return "secret"
        if _URL_RE.match(text):
            return "url"
        if _EMAIL_RE.match(text):
            return "email"
        lowered = text.lower()
        if lowered in ("true", "false"):
            return "boolean"
        if re.fullmatch(r"-?\d+", text):
            return "integer"
    return "string"


def _register_param(
    params_by_name: dict[str, ParameterSpec],
    *,
    name: str,
    value: Any,
    step_index: int,
    key_name: str = "",
    is_secret: bool = False,
) -> str:
    effective_secret = bool(is_secret or _is_secret_key(key_name) or name.startswith("secret_"))
    if effective_secret:
        final_name = _normalize_secret_name(name)
        existing = params_by_name.get(final_name)
        if existing is not None:
            existing.occurrences += 1
            if step_index not in existing.source_steps:
                existing.source_steps.append(step_index)
        else:
            params_by_name[final_name] = ParameterSpec(
                name=final_name,
                param_type="secret",
                required=True,
                default=None,
                secret=True,
                runtime_only=True,
                occurrences=1,
                source_steps=[step_index],
            )
        return final_name

    clean_name = _slugify(name, fallback="param")
    param_type = infer_param_type(value, key_name=key_name, is_secret=False)
    existing = params_by_name.get(clean_name)
    if existing is not None:
        existing.occurrences += 1
        if step_index not in existing.source_steps:
            existing.source_steps.append(step_index)
    else:
        params_by_name[clean_name] = ParameterSpec(
            name=clean_name,
            param_type=param_type,
            required=True,
            default=value,
            secret=False,
            runtime_only=False,
            occurrences=1,
            source_steps=[step_index],
        )
    return clean_name


def parameterize_url(
    url: str,
    params_by_name: dict[str, ParameterSpec],
    *,
    step_index: int,
) -> str:
    """Parameterize dynamic query values and numeric/UUID/token path segments of a URL."""
    if not isinstance(url, str) or not _URL_RE.match(url.strip()):
        return url

    parts = urlsplit(url.strip())

    # Dynamic path segments
    segments = parts.path.split("/")
    new_segments: list[str] = []
    for idx, seg in enumerate(segments):
        if _is_dynamic_path_segment(seg):
            prev_seg = segments[idx - 1] if idx > 0 and segments[idx - 1] else "id"
            base_name = f"{_slugify(prev_seg, fallback='path')}_id"
            param_name = _register_param(
                params_by_name,
                name=base_name,
                value=seg,
                step_index=step_index,
                key_name=base_name,
            )
            new_segments.append(f"{{{{{param_name}}}}}")
        else:
            new_segments.append(seg)
    new_path = "/".join(new_segments)

    # Query parameters
    if parts.query:
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        new_pairs: list[tuple[str, str]] = []
        for q_key, q_val in pairs:
            if _EXACT_PLACEHOLDER_RE.match(q_val):
                match = _EXACT_PLACEHOLDER_RE.match(q_val)
                token_name = match.group(1) if match else q_key
                secret_flag = token_name.startswith("secret_") or _is_secret_key(q_key)
                final_name = _register_param(
                    params_by_name,
                    name=token_name,
                    value=None if secret_flag else q_val,
                    step_index=step_index,
                    key_name=q_key,
                    is_secret=secret_flag,
                )
                new_pairs.append((q_key, f"{{{{{final_name}}}}}"))
            elif _REDACTED_PLACEHOLDER_RE.match(q_val) or _is_secret_key(q_key):
                final_name = _register_param(
                    params_by_name,
                    name=q_key,
                    value=None,
                    step_index=step_index,
                    key_name=q_key,
                    is_secret=True,
                )
                new_pairs.append((q_key, f"{{{{{final_name}}}}}"))
            else:
                final_name = _register_param(
                    params_by_name,
                    name=q_key,
                    value=q_val,
                    step_index=step_index,
                    key_name=q_key,
                    is_secret=False,
                )
                new_pairs.append((q_key, f"{{{{{final_name}}}}}"))
        new_query = urlencode(new_pairs, safe="{}")
    else:
        new_query = ""

    return urlunsplit((parts.scheme, parts.netloc, new_path, new_query, parts.fragment))


def parameterize_trajectory(
    trajectory: Any,
    *,
    extra_params: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Redact and parameterize a trajectory into step dicts and parameter specs."""
    if isinstance(trajectory, (TrajectoryRecord, Mapping)):
        record = redact_trajectory_record(trajectory)
    else:
        raise TypeError(
            f"trajectory must be TrajectoryRecord or Mapping, got {type(trajectory).__name__}"
        )

    params_by_name: dict[str, ParameterSpec] = {}
    value_to_param: dict[str, str] = {}
    steps_out: list[dict[str, Any]] = []

    for idx, step in enumerate(record.steps):
        step_dict = step.to_dict() if hasattr(step, "to_dict") else copy.deepcopy(dict(step))
        step_index = int(step_dict.get("index", idx))
        action = str(step_dict.get("action", "")).strip().lower()
        target = step_dict.get("target")
        target_dict = dict(target) if isinstance(target, Mapping) else {}
        metadata = step_dict.get("metadata")
        meta_dict = dict(metadata) if isinstance(metadata, Mapping) else {}

        url_raw = step_dict.get("url") or target_dict.get("url") or meta_dict.get("url") or ""
        url_template = ""
        if isinstance(url_raw, str) and url_raw.strip():
            url_template = parameterize_url(url_raw, params_by_name, step_index=step_index)
            if _URL_RE.match(url_raw.strip()):
                _register_param(
                    params_by_name,
                    name="url" if "url" not in params_by_name else f"step_{step_index}_url",
                    value=url_raw.strip(),
                    step_index=step_index,
                    key_name="url",
                    is_secret=False,
                )

        raw_value = step_dict.get("value")
        if raw_value is None and "value" in meta_dict:
            raw_value = meta_dict.get("value")

        hint_name = str(
            step_dict.get("input_name")
            or target_dict.get("name")
            or target_dict.get("selector")
            or meta_dict.get("input_name")
            or f"step_{step_index}_input"
        )
        is_secret = bool(
            step_dict.get("is_secret")
            or meta_dict.get("is_secret")
            or _is_secret_key(hint_name)
            or (isinstance(raw_value, str) and bool(_SECRET_PLACEHOLDER_RE.match(raw_value.strip())))
            or (isinstance(raw_value, str) and bool(_REDACTED_PLACEHOLDER_RE.match(raw_value.strip())))
        )

        value_template: Any = raw_value
        input_name = str(step_dict.get("input_name") or "")

        if raw_value is not None and raw_value != "":
            if isinstance(raw_value, str):
                text = raw_value.strip()
                secret_match = _SECRET_PLACEHOLDER_RE.match(text)
                exact_match = _EXACT_PLACEHOLDER_RE.match(text)
                if secret_match:
                    pname = _register_param(
                        params_by_name,
                        name=secret_match.group(1),
                        value=None,
                        step_index=step_index,
                        key_name=secret_match.group(1),
                        is_secret=True,
                    )
                    value_template = f"{{{{{pname}}}}}"
                    input_name = pname
                    is_secret = True
                elif exact_match:
                    tok = exact_match.group(1)
                    tok_secret = tok.startswith("secret_") or _is_secret_key(tok)
                    pname = _register_param(
                        params_by_name,
                        name=tok,
                        value=None if tok_secret else text,
                        step_index=step_index,
                        key_name=tok,
                        is_secret=tok_secret,
                    )
                    value_template = f"{{{{{pname}}}}}"
                    input_name = pname
                    is_secret = tok_secret
                elif is_secret or _REDACTED_PLACEHOLDER_RE.match(text):
                    pname = _register_param(
                        params_by_name,
                        name=hint_name,
                        value=None,
                        step_index=step_index,
                        key_name=hint_name,
                        is_secret=True,
                    )
                    value_template = f"{{{{{pname}}}}}"
                    input_name = pname
                    is_secret = True
                elif action in _URL_ACTIONS and _URL_RE.match(text):
                    url_template = parameterize_url(text, params_by_name, step_index=step_index)
                    value_template = url_template
                    input_name = input_name or "url"
                else:
                    reused = value_to_param.get(text)
                    if reused is not None:
                        spec = params_by_name[reused]
                        spec.occurrences += 1
                        if step_index not in spec.source_steps:
                            spec.source_steps.append(step_index)
                        pname = reused
                    else:
                        pname = _register_param(
                            params_by_name,
                            name=hint_name,
                            value=text,
                            step_index=step_index,
                            key_name=hint_name,
                            is_secret=False,
                        )
                        value_to_param[text] = pname
                    value_template = f"{{{{{pname}}}}}"
                    input_name = pname
            else:
                pname = _register_param(
                    params_by_name,
                    name=hint_name,
                    value=None if is_secret else raw_value,
                    step_index=step_index,
                    key_name=hint_name,
                    is_secret=is_secret,
                )
                value_template = f"{{{{{pname}}}}}"
                input_name = pname

        step_dict["index"] = step_index
        step_dict["url_template"] = url_template
        step_dict["value_template"] = value_template
        step_dict["input_name"] = input_name
        step_dict["is_secret"] = is_secret
        steps_out.append(step_dict)

    if extra_params:
        for key, val in extra_params.items():
            secret_flag = _is_secret_key(key) or str(key).startswith("secret_")
            _register_param(
                params_by_name,
                name=key,
                value=None if secret_flag else val,
                step_index=-1,
                key_name=key,
                is_secret=secret_flag,
            )

    params_dict = {name: spec.to_dict() for name, spec in params_by_name.items()}
    return steps_out, params_dict


@register_trajectory_cell
class ParameterizerCell(TrajectoryCell):
    """Drop-in cell that populates ``context.steps`` and ``context.parameters``."""

    cell_id = "parameterizer"
    stage = "parameterize"
    priority = 10

    def apply(self, context: CellContext) -> CellContext:
        steps, parameters = parameterize_trajectory(
            context.trajectory,
            extra_params=context.extra_params,
        )
        context.steps = steps
        context.parameters = parameters
        return context


__all__ = [
    "ParameterSpec",
    "ParameterizerCell",
    "infer_param_type",
    "parameterize_trajectory",
    "parameterize_url",
]
