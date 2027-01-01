"""Pure, stateless helper cells extracted from smartscripts/__main__ & squads/speciation_engine.

FS-3 #9015 (Epic #9007) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.smartscripts.__main__`` or
  ``fractalpus.squads.speciation_engine`` at module load time.
- Uses ``datetime.timezone.utc`` (never ``datetime.UTC``).
- Python stdlib only.
"""

from __future__ import annotations

import json
import math
import re
import shlex
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# smartscripts/__main__ pure helpers
# ---------------------------------------------------------------------------


def parse_typed_value(raw: str) -> Any:
    """Parse a raw CLI string into bool, int, float, or str."""
    lowered = raw.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def parse_conditions(
    raw_items: Sequence[str] | None,
    *,
    condition_cls: Callable[..., Any],
) -> list[Any]:
    """Parse CLI condition strings (JSON object or ``field_path=value``)."""
    if not raw_items:
        return []
    result: list[Any] = []
    for raw in raw_items:
        text = str(raw).strip()
        if not text:
            continue
        if text.startswith("{"):
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError(
                    f"Invalid condition JSON: expected object, got {type(data).__name__}"
                )
            field_path = str(data["field_path"])
            raw_op = str(data.get("operator", data.get("op", "equals")))
            op = "equals" if raw_op == "eq" else raw_op
            result.append(
                condition_cls(
                    name=str(data.get("name", field_path)),
                    field_path=field_path,
                    operator=op,
                    expected=data.get("expected", data.get("value")),
                )
            )
        elif "=" in text:
            field_path, val = text.split("=", 1)
            fp = field_path.strip()
            result.append(
                condition_cls(
                    name=fp,
                    field_path=fp,
                    operator="equals",
                    expected=parse_typed_value(val.strip()),
                )
            )
        else:
            raise ValueError(
                f"Invalid condition {raw!r}: expected JSON object or field_path=value"
            )
    return result


def parse_value_for_schema_type(
    raw: str,
    schema_type: str | None,
    *,
    json_loader: Callable[[str], Any] = json.loads,
) -> Any:
    """Coerce a raw CLI string according to an optional declared schema type."""
    if schema_type is None or not schema_type.strip():
        return parse_typed_value(raw)
    norm = schema_type.strip().lower()
    if norm in ("str", "string"):
        return raw
    if norm == "int":
        try:
            return int(raw)
        except ValueError:
            return raw
    if norm == "float":
        try:
            return float(raw)
        except ValueError:
            return raw
    if norm == "bool":
        lowered = raw.lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
        return raw
    if norm in ("list", "dict"):
        try:
            parsed = json_loader(raw)
        except ValueError:
            return raw
        if norm == "list" and isinstance(parsed, list):
            return parsed
        if norm == "dict" and isinstance(parsed, dict):
            return parsed
        return raw
    return parse_typed_value(raw)


def parse_inputs(
    pairs: Sequence[str] | None,
    *,
    schema_types: Mapping[str, str] | None = None,
    json_loader: Callable[[str], Any] = json.loads,
) -> dict[str, Any]:
    """Parse CLI ``--input`` entries (JSON object or ``key=value``)."""
    inputs: dict[str, Any] = {}
    if not pairs:
        return inputs
    for item in pairs:
        stripped = item.strip()
        if stripped.startswith("{") and "=" not in stripped.split(":", 1)[0]:
            parsed_obj = json_loader(stripped)
            if not isinstance(parsed_obj, dict):
                raise ValueError(f"Invalid --input {item!r}: expected JSON object")
            inputs.update(parsed_obj)
            continue
        if "=" not in item:
            raise ValueError(f"Invalid --input {item!r}: expected key=value")
        key, value = item.split("=", 1)
        if not key:
            raise ValueError(f"Invalid --input {item!r}: key cannot be empty")
        if schema_types is not None:
            inputs[key] = parse_value_for_schema_type(
                value, schema_types.get(key), json_loader=json_loader
            )
        else:
            inputs[key] = parse_typed_value(value)
    return inputs


def strip_leading_dashdash(argv: Sequence[str] | None) -> list[str]:
    """Return argv as a list with a single leading ``--`` removed if present."""
    items = list(argv or [])
    if items and items[0] == "--":
        items = items[1:]
    return items


def split_cmd_string_windows(cmd_opt: str) -> list[str]:
    """Pure-Python Windows CommandLineToArgvW splitter preserving backslashes."""
    args: list[str] = []
    i = 0
    n = len(cmd_opt)
    while i < n:
        while i < n and cmd_opt[i] in (" ", "\t"):
            i += 1
        if i >= n:
            break
        buf: list[str] = []
        in_quotes = False
        while i < n:
            ch = cmd_opt[i]
            if ch == "\\":
                num_bs = 0
                while i < n and cmd_opt[i] == "\\":
                    num_bs += 1
                    i += 1
                if i < n and cmd_opt[i] == '"':
                    buf.append("\\" * (num_bs // 2))
                    if num_bs % 2 == 1:
                        buf.append('"')
                        i += 1
                    else:
                        if in_quotes and i + 1 < n and cmd_opt[i + 1] == '"':
                            buf.append('"')
                            i += 2
                        else:
                            in_quotes = not in_quotes
                            i += 1
                else:
                    buf.append("\\" * num_bs)
            elif ch == '"':
                if in_quotes and i + 1 < n and cmd_opt[i + 1] == '"':
                    buf.append('"')
                    i += 2
                else:
                    in_quotes = not in_quotes
                    i += 1
            elif ch in (" ", "\t") and not in_quotes:
                break
            else:
                buf.append(ch)
                i += 1
        args.append("".join(buf))
    return args


def split_cmd_string(cmd_opt: str, *, is_windows: bool | None = None) -> list[str]:
    """Split a command string into argv using platform-appropriate rules."""
    if not cmd_opt or not cmd_opt.strip():
        return []
    use_windows = (sys.platform == "win32") if is_windows is None else bool(is_windows)
    if use_windows:
        if sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes

                shell32 = ctypes.windll.shell32
                kernel32 = ctypes.windll.kernel32
                shell32.CommandLineToArgvW.argtypes = [
                    wintypes.LPCWSTR,
                    ctypes.POINTER(ctypes.c_int),
                ]
                shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
                kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
                kernel32.LocalFree.restype = wintypes.HLOCAL

                argc = ctypes.c_int(0)
                argv_ptr = shell32.CommandLineToArgvW(cmd_opt, ctypes.byref(argc))
                if argv_ptr:
                    try:
                        return [argv_ptr[idx] for idx in range(argc.value)]
                    finally:
                        kernel32.LocalFree(argv_ptr)
            except (OSError, AttributeError, ValueError):
                pass
        return split_cmd_string_windows(cmd_opt)
    try:
        return shlex.split(cmd_opt, posix=True)
    except ValueError:
        return cmd_opt.split()


def extract_input_schema_summary(manifest: Any) -> list[dict[str, Any]]:
    """Summarize ``manifest.input_schema`` entries into JSON-serializable dicts."""
    schema_items: list[dict[str, Any]] = []
    for spec in getattr(manifest, "input_schema", None) or ():
        if isinstance(spec, Mapping):
            name = str(spec.get("name", ""))
            param_type = str(spec.get("param_type", spec.get("type", "any")))
            required = bool(spec.get("required", False))
            default = spec.get("default")
            description = str(spec.get("description", ""))
        else:
            name = str(getattr(spec, "name", ""))
            param_type = str(getattr(spec, "param_type", "any"))
            required = bool(getattr(spec, "required", False))
            default = getattr(spec, "default", None)
            description = str(getattr(spec, "description", ""))
        entry: dict[str, Any] = {
            "name": name,
            "param_type": param_type,
            "required": required,
            "default": default,
        }
        if description:
            entry["description"] = description
        schema_items.append(entry)
    return schema_items


def compute_gear_breakdown(manifest: Any) -> dict[str, int]:
    """Count S0/S1/S2 step distribution across a SmartScript manifest."""
    counts = {"S0": 0, "S1": 0, "S2": 0}
    s1_markers = (
        "jev",
        "triage",
        "classify",
        "classifier",
        "browser",
        "vision",
        "ocr",
        "http",
        "api",
        "probe",
    )
    s2_markers = (
        "llm",
        "agent",
        "model",
        "prompt",
        "reason",
        "synthesize",
        "system2",
        "heal",
    )
    for step in getattr(manifest, "steps", None) or ():
        if isinstance(step, Mapping):
            raw_gear = step.get("gear") or step.get("tier")
            step_kind = str(step.get("step_kind", "")).strip().lower()
            modality = str(step.get("modality", "")).strip().lower()
        else:
            raw_gear = getattr(step, "gear", None) or getattr(step, "tier", None)
            step_kind = str(getattr(step, "step_kind", "")).strip().lower()
            modality = str(getattr(step, "modality", "")).strip().lower()
        if raw_gear is not None:
            g = str(raw_gear).strip().upper()
            if g in ("S0", "0"):
                counts["S0"] += 1
                continue
            if g in ("S1", "1"):
                counts["S1"] += 1
                continue
            if g in ("S2", "2"):
                counts["S2"] += 1
                continue
        combined = f"{step_kind} {modality}"
        if any(m in combined for m in s2_markers):
            counts["S2"] += 1
        elif any(m in combined for m in s1_markers):
            counts["S1"] += 1
        else:
            counts["S0"] += 1
    return counts


# ---------------------------------------------------------------------------
# squads/speciation_engine pure helpers
# ---------------------------------------------------------------------------

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 ``Z`` format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(value: str) -> str:
    """Normalize arbitrary text into a lowercase hyphenated slug."""
    cleaned = _SLUG_RE.sub("-", str(value or "").strip().lower()).strip("-")
    return cleaned or "domain"


def squad_id_for_domain(domain: str) -> str:
    """Convert a domain label into its canonical ``*-squad`` identifier."""
    slug = slugify(domain)
    if slug.endswith("-squad"):
        return slug
    return f"{slug}-squad"


def tokenize(text: str) -> set[str]:
    """Extract lowercase alphanumeric/underscore tokens of length >= 2."""
    return {tok for tok in _TOKEN_RE.findall(str(text or "").lower()) if len(tok) >= 2}


def as_float(value: Any, default: float = 0.0) -> float:
    """Safely convert a non-bool value to a finite float."""
    if isinstance(value, bool):
        return default
    try:
        val = float(value)
    except (TypeError, ValueError):
        return default
    return val if math.isfinite(val) else default


def as_str_tuple(value: Any) -> tuple[str, ...]:
    """Coerce a scalar or iterable into a tuple of non-empty strings."""
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(str(x) for x in value if str(x))
    return (str(value),)


def normalize_rel_path(path_str: str) -> str:
    """Normalize a relative path to POSIX separators without leading ``./``."""
    return str(path_str or "").replace("\\", "/").lstrip("./")


def directory_glob_for_files(files: Sequence[str], fallback: str) -> str:
    """Return a clean non-overlapping glob covering a group of relative paths."""
    if not files:
        return fallback
    norm_files = sorted({normalize_rel_path(f) for f in files if normalize_rel_path(f)})
    if not norm_files:
        return fallback
    if len(norm_files) == 1:
        return norm_files[0]
    prefixes: list[str] = []
    for rel in norm_files:
        parts = rel.split("/")
        prefixes.append(parts[0] if len(parts) > 1 else rel)
    common = Counter(prefixes).most_common(1)[0][0]
    if "/" not in common and "." in common:
        return norm_files[0]
    return f"{common}/**"


def file_has_signal_token(rel_lower: str, tokens: Sequence[str]) -> bool:
    """Return True if any signal token appears in ``rel_lower``."""
    for tok in tokens:
        if tok in rel_lower:
            return True
    return False


def normalize_outcome_row(
    row: Mapping[str, Any],
    *,
    normalize_family: Callable[..., str] | None = None,
) -> dict[str, Any]:
    """Normalize either a RoleOutcomeEventV1 dict or a lightweight outcome dict."""
    if "verified_pass" in row:
        verified = bool(row.get("verified_pass"))
    elif "passed" in row:
        verified = bool(row.get("passed"))
    elif "success" in row:
        verified = bool(row.get("success"))
    else:
        verified = False

    def _norm_family(val: Any) -> str:
        if normalize_family is not None:
            return normalize_family(val, default="general")
        cleaned = str(val or "").strip().lower()
        return cleaned or "general"

    role_id = str(row.get("role_id") or row.get("squad_id") or "").strip()
    squad_id = str(row.get("squad_id") or "").strip()
    task_family = _norm_family(row.get("task_family"))
    raw_sem = row.get("semantic_task_family")
    sem_family = (
        _norm_family(raw_sem)
        if raw_sem is not None and str(raw_sem).strip()
        else ""
    )
    overlay_list = list(as_str_tuple(row.get("overlay_ids")))
    single_overlay = str(row.get("overlay_id") or "").strip()
    if single_overlay and single_overlay not in overlay_list:
        overlay_list.append(single_overlay)
    overlay_ids = tuple(overlay_list)
    event_id = str(row.get("event_id") or "").strip()
    cost_usd = as_float(
        row.get("token_cost_usd", row.get("cost_usd", 0.0)),
        0.0,
    )
    latency_sec = as_float(row.get("latency_sec", 0.0), 0.0)

    normalized = dict(row)
    normalized["event_id"] = event_id
    normalized["role_id"] = role_id
    if squad_id:
        normalized["squad_id"] = squad_id
    normalized["task_family"] = task_family
    if sem_family:
        normalized["semantic_task_family"] = sem_family
    normalized["overlay_ids"] = list(overlay_ids)
    normalized["verified_pass"] = verified
    normalized["token_cost_usd"] = cost_usd
    normalized["latency_sec"] = latency_sec
    return normalized


def is_glob_broader(glob_a: str, glob_b: str) -> bool:
    """Prove containment only for normalized recursive directory prefixes."""
    return glob_a != glob_b and (
        glob_a == "**" or (glob_a.endswith("/**") and glob_b.startswith(glob_a[:-2]))
    )


def canonicalize_disjoint_globs(
    globs: Sequence[str],
    *,
    normalize_glob: Callable[[str], str] = normalize_rel_path,
) -> tuple[str, ...]:
    """Remove proven redundancies and leave all other conflicts for the verifier."""
    cleaned: dict[str, None] = {}
    for raw_g in globs:
        norm = normalize_glob(raw_g)
        if not norm:
            continue
        if norm.endswith("/"):
            norm += "**"
        cleaned[norm] = None

    return tuple(
        candidate
        for candidate in cleaned
        if not any(is_glob_broader(other, candidate) for other in cleaned)
    )


def derive_disjoint_builder_globs(
    squad_id: str,
    domain_files: Sequence[str],
    explicit_globs: Sequence[str] = (),
    *,
    normalize_glob: Callable[[str], str] = normalize_rel_path,
    partition_fn: Callable[..., list[tuple[str, tuple[str, ...]]]] | None = None,
    generic_dirs: frozenset[str] = frozenset(),
) -> list[tuple[str, tuple[str, ...]]]:
    """Partition domain files into strictly disjoint horizontal builder slices."""
    if explicit_globs:
        clean = list(canonicalize_disjoint_globs(explicit_globs, normalize_glob=normalize_glob))
        if clean:
            if len(clean) == 1:
                return [("builder-core", (clean[0],))]
            slices: list[tuple[str, tuple[str, ...]]] = []
            for idx, glob_pat in enumerate(clean):
                slug = slugify(Path(glob_pat.rstrip("/*")).name or f"slice-{idx + 1}")
                slices.append((f"builder-{slug}-{idx + 1}", (glob_pat,)))
            return slices

    base_slug = slugify(squad_id.removesuffix("-squad"))
    if partition_fn is not None:
        return partition_fn(
            domain_files,
            generic_dirs=generic_dirs,
            prefix_label="builder",
            default_fallback=("builder-core", (f"src/{base_slug}/**",)),
        )
    fallback_glob = directory_glob_for_files(domain_files, f"src/{base_slug}/**")
    return [("builder-core", (fallback_glob,))]


def canon_token(value: str) -> str:
    """Normalize a token to stripped lowercase with hyphens instead of underscores."""
    return str(value or "").strip().lower().replace("_", "-")
