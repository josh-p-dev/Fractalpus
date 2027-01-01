"""Pure, stateless helper cells extracted from local_self_upgrade & capability_discovery.

EW-3 #8858 (Epic #8852) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.local_self_upgrade`` or
  ``fractalpus.capability_discovery`` at module load time.
- Uses ``datetime.timezone.utc`` (never ``datetime.UTC``).
- Python stdlib only.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import zipfile
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# local_self_upgrade pure helpers
# ---------------------------------------------------------------------------

_SEMVER_PARSE_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)
_FRACTALPUS_EXE_RE = re.compile(r"^fractalpus(?:\.exe|\.cmd|\.bat)?$", re.IGNORECASE)
_PYTHON_EXE_RE = re.compile(
    r"^(?:python(?:\d+(?:\.\d+)*)?|py)(?:\.exe)?$", re.IGNORECASE
)
_PYTHON_VALUE_FLAGS: frozenset[str] = frozenset({"-W", "-X", "-Q"})
_PYTHON_BOOL_FLAGS_RE = re.compile(r"^-[bBdEhiIOqsSuvVx3]+$")
_WHEEL_CANONICAL_VERIFY_MEMBERS: tuple[str, ...] = (
    "fractalpus/__init__.py",
    "fractalpus/cli.py",
    "fractalpus/local_self_upgrade.py",
    "fractalpus/mcp_server.py",
)


def is_malformed_entry_name(name: str) -> bool:
    """Reject empty, traversal, control-char, or Windows-invalid/PUA-colon names."""
    if not name or name in (".", ".."):
        return True
    if name.endswith((" ", ".")):
        return True
    for ch in name:
        code = ord(ch)
        if code < 0x20 or ch in ':<>"|?*' or 0xE000 <= code <= 0xF8FF:
            return True
    return False


def parse_semver_tuple(raw: str | None) -> tuple[int, int, int, int] | None:
    """Parse ``[v]X.Y.Z[-pre][+build]`` into ``(major, minor, patch, is_release)``."""
    text = str(raw or "").strip()
    if not text:
        return None
    match = _SEMVER_PARSE_RE.match(text)
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    is_release = 0 if match.group(4) else 1
    return (major, minor, patch, is_release)


def is_proven_older_version(proc_ver: str, target_ver: str) -> bool:
    """Return True only when ``proc_ver`` is strictly and unambiguously older than ``target_ver``."""
    p_tuple = parse_semver_tuple(proc_ver)
    t_tuple = parse_semver_tuple(target_ver)
    if p_tuple is None or t_tuple is None:
        return False
    if p_tuple[:3] != t_tuple[:3]:
        return p_tuple[:3] < t_tuple[:3]
    # Same major.minor.patch: prerelease < final release; two prereleases are ambiguous.
    return p_tuple[3] == 0 and t_tuple[3] == 1


def split_cmdline_tokens(cmdline: str) -> list[str]:
    """Split a command line string into stripped tokens safely."""
    text = str(cmdline or "").strip()
    if not text:
        return []
    try:
        raw_tokens = shlex.split(text, posix=(os.name != "nt"))
    except ValueError:
        raw_tokens = text.split()
    return [tok.strip().strip('"').strip("'") for tok in raw_tokens if tok.strip().strip('"').strip("'")]


def exe_basename_lower(token: str) -> str:
    """Return lowercase basename for a POSIX or Windows executable path token."""
    return token.replace("\\", "/").rsplit("/", 1)[-1].lower()


def is_exact_mcp_serve_cmdline(
    cmdline: str,
    *,
    fractalpus_exe_re: re.Pattern[str] = _FRACTALPUS_EXE_RE,
    python_exe_re: re.Pattern[str] = _PYTHON_EXE_RE,
    python_value_flags: frozenset[str] = _PYTHON_VALUE_FLAGS,
    python_bool_flags_re: re.Pattern[str] = _PYTHON_BOOL_FLAGS_RE,
) -> bool:
    """Match only real ``fractalpus mcp serve`` or ``python -m fractalpus mcp serve`` invocations."""
    tokens = split_cmdline_tokens(cmdline)
    if len(tokens) < 3:
        return False
    exe_name = exe_basename_lower(tokens[0])
    if fractalpus_exe_re.match(exe_name):
        return tokens[1].lower() == "mcp" and tokens[2].lower() == "serve"
    if python_exe_re.match(exe_name):
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "-m":
                return (
                    idx + 3 < len(tokens)
                    and tokens[idx + 1].lower() == "fractalpus"
                    and tokens[idx + 2].lower() == "mcp"
                    and tokens[idx + 3].lower() == "serve"
                )
            if tok in python_value_flags:
                idx += 2
                continue
            if tok.startswith(("-X", "-W", "-Q")) and len(tok) > 2:
                idx += 1
                continue
            if python_bool_flags_re.match(tok):
                idx += 1
                continue
            return False
    return False


def extract_wheel_verification_digests(
    whl: Path,
    *,
    canonical_members: Sequence[str] = _WHEEL_CANONICAL_VERIFY_MEMBERS,
) -> dict[str, str]:
    """Return ``{rel_inside_fractalpus_pkg: sha256_hex}`` for key Python files inside ``whl``."""
    digests: dict[str, str] = {}
    try:
        with zipfile.ZipFile(whl, "r") as zf:
            names = set(zf.namelist())
            targets = [m for m in canonical_members if m in names]
            if not targets:
                targets = sorted(
                    n
                    for n in names
                    if n.startswith("fractalpus/") and n.endswith(".py") and not n.endswith("/")
                )[:8]
            for member in targets:
                rel = member[len("fractalpus/") :]
                if not rel:
                    continue
                digests[rel] = hashlib.sha256(zf.read(member)).hexdigest().lower()
    except (OSError, zipfile.BadZipFile, KeyError):
        return {}
    return digests


def format_stripped_path_canary_failures(verify_info: dict[str, Any]) -> list[str]:
    """Return compact failed stripped-path hook entry names/errors for diagnostics."""
    stripped_res = verify_info.get("stripped_path_canary")
    if not isinstance(stripped_res, dict):
        return []
    failures: list[str] = []
    top_err = stripped_res.get("error")
    if top_err:
        failures.append(str(top_err))
    for row in stripped_res.get("results", []):
        if isinstance(row, dict) and not row.get("ok"):
            entry = str(row.get("entry") or row.get("event") or "hook")
            err = str(row.get("error") or f"exit_code={row.get('exit_code')}")
            failures.append(f"{entry}: {err}")
    return failures[:6]


def format_stripped_path_failure_note(verify_info: dict[str, Any]) -> str:
    """Return a diagnostic suffix describing stripped-path canary failure classification."""
    if verify_info.get("stripped_path_canary_ok", True):
        return ""
    kind = str(verify_info.get("stripped_path_failure_kind") or "genuine_breakage")
    if (
        kind == "transient_cpu_load_timeout"
        and verify_info.get("canary_5of5_ok")
        and verify_info.get("native_deny_parity_ok")
    ):
        return (
            ", stripped_path_failure_kind=transient_cpu_load_timeout "
            "(canary 5/5 and native deny parity passed; retry upgrade when CPU load settles)"
        )
    return f", stripped_path_failure_kind={kind}"


def extract_version_from_proc(entry: dict[str, Any]) -> str:
    """Extract an unambiguous version string declared by a process entry."""
    declared: list[str] = []
    raw_ver = entry.get("version")
    if isinstance(raw_ver, str) and raw_ver.strip():
        declared.append(raw_ver.strip())
    tokens = split_cmdline_tokens(str(entry.get("cmdline") or ""))
    for idx, tok in enumerate(tokens):
        if tok == "--version":
            if idx + 1 < len(tokens) and tokens[idx + 1].strip():
                declared.append(tokens[idx + 1].strip())
        elif tok.startswith("--version="):
            val = tok.split("=", 1)[1].strip()
            if val:
                declared.append(val)
    if not declared:
        return ""
    if len(set(declared)) != 1:
        return ""
    return declared[0]


def parse_iso_timestamp_seconds(raw: Any) -> float | None:
    """Parse an ISO-8601 timestamp string into POSIX epoch seconds (UTC if naive)."""
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


# ---------------------------------------------------------------------------
# capability_discovery pure helpers
# ---------------------------------------------------------------------------

_DEFAULT_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def extract_str_list(raw: Any) -> list[str]:
    """Normalize a list/tuple/set of strings to unique lowercase stripped items."""
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = item.strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def apply_banned_policy_layer(
    subs: list[str] | None,
    global_allow: set[str],
    provider_allow: dict[str, set[str]],
    layer: Any,
    *,
    default_banned_substrings: Sequence[str] = (),
) -> list[str] | None:
    """Apply a single banned-model policy layer (list/tuple or dict) onto accumulators."""
    if layer is None:
        return subs
    if isinstance(layer, (list, tuple)):
        extra = extract_str_list(layer)
        base = list(default_banned_substrings) if subs is None else list(subs)
        for item in extra:
            if item not in base:
                base.append(item)
        return base
    if not isinstance(layer, dict):
        return subs

    raw_mode = layer.get("mode", "merge")
    mode = str(raw_mode).strip().lower() if isinstance(raw_mode, str) else "merge"
    if mode not in ("merge", "replace"):
        mode = "merge"

    if mode == "replace":
        raw_univ = layer.get("universal_substrings")
        cur: list[str] | None = (
            extract_str_list(raw_univ) if isinstance(raw_univ, (list, tuple, set)) else []
        )
        global_allow.clear()
        provider_allow.clear()
    else:
        cur = list(subs) if subs is not None else None
        raw_univ = layer.get("universal_substrings")
        if isinstance(raw_univ, (list, tuple, set)):
            if cur is None:
                cur = list(default_banned_substrings)
            for item in extract_str_list(raw_univ):
                if item not in cur:
                    cur.append(item)

    raw_allow = layer.get("allow_overrides")
    if isinstance(raw_allow, (list, tuple, set)):
        global_allow.update(extract_str_list(raw_allow))
    elif isinstance(raw_allow, dict):
        for k, v in raw_allow.items():
            key = str(k).strip().lower()
            if not key:
                continue
            vals = extract_str_list(v)
            if key == "*":
                global_allow.update(vals)
            else:
                provider_allow.setdefault(key, set()).update(vals)

    unban = set(extract_str_list(layer.get("unban_substrings")))
    if unban:
        base_for_unban = list(default_banned_substrings) if cur is None else cur
        cur = [item for item in base_for_unban if item not in unban]

    return cur


def sanitize_provider_entry(
    prov_name: str,
    prov: dict[str, Any],
    banned_subs: tuple[str, ...],
    global_allow: frozenset[str],
    provider_allow: dict[str, frozenset[str]],
) -> None:
    """Scrub banned ``default_model`` in place for a disabled provider entry."""
    if bool(prov.get("enabled")):
        return
    raw_model = prov.get("default_model")
    if not isinstance(raw_model, str):
        return
    model_low = raw_model.strip().lower()
    if not model_low or model_low in global_allow:
        return
    norm_key = prov_name.strip().lower()
    for alias in (norm_key, norm_key.replace("-", "_"), norm_key.replace("_", "-")):
        if model_low in provider_allow.get(alias, frozenset()):
            return
    if any(sub in model_low for sub in banned_subs):
        prov["default_model"] = None
        prov["default_model_scrubbed"] = True


def tokenize_context(
    text: str,
    *,
    token_re: re.Pattern[str] = _DEFAULT_TOKEN_RE,
    stopwords: frozenset[str] = frozenset(),
) -> set[str]:
    """Tokenize free-form text into lowercase non-stopword tokens (splitting underscores)."""
    tokens: set[str] = set()
    for raw in token_re.findall(text.lower()):
        if raw not in stopwords:
            tokens.add(raw)
        if "_" in raw:
            tokens.update(
                part
                for part in raw.split("_")
                if len(part) >= 2 and part not in stopwords
            )
    return tokens


def extract_context_tokens(
    task_context: str | dict[str, Any] | None,
    *,
    token_re: re.Pattern[str] = _DEFAULT_TOKEN_RE,
    stopwords: frozenset[str] = frozenset(),
) -> tuple[set[str], str]:
    """Extract ``(tokens, lower_blob)`` from a string or structured task context dict."""
    if not task_context:
        return set(), ""
    if isinstance(task_context, str):
        return (
            tokenize_context(task_context, token_re=token_re, stopwords=stopwords),
            task_context.lower(),
        )
    if isinstance(task_context, dict):
        parts: list[str] = []
        for key in ("task", "goal", "description", "error", "query", "summary"):
            val = task_context.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val)
        files = task_context.get("files")
        if isinstance(files, (list, tuple)):
            for f in files:
                if isinstance(f, str) and f.strip():
                    parts.append(f.replace("/", " ").replace("\\", " ").replace(".", " "))
        elif isinstance(files, str) and files.strip():
            parts.append(files.replace("/", " ").replace("\\", " ").replace(".", " "))
        tags = task_context.get("tags")
        if isinstance(tags, (list, tuple)):
            parts.extend(str(t) for t in tags if t)
        blob = " ".join(parts)
        return (
            tokenize_context(blob, token_re=token_re, stopwords=stopwords),
            blob.lower(),
        )
    return set(), ""


def normalize_provenance_and_metadata(
    provenance: str | Mapping[str, Any] | None = None,
    *,
    detail: Mapping[str, Any] | None = None,
    details: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    promote_legacy_dict_to_live: bool = False,
    provenance_unknown: str = "unknown",
    provenance_live: str = "live_execution",
    valid_provenances: frozenset[str] = frozenset(),
    non_live_sources: frozenset[str] = frozenset(),
    non_live_flags: Sequence[str] = (),
) -> tuple[str, dict[str, Any]]:
    """Normalize provenance into a canonical string without promoting non-live inputs."""
    merged: dict[str, Any] = {}
    canonical_prov = provenance_unknown

    if isinstance(provenance, Mapping):
        merged.update(dict(provenance))
        raw_source = provenance.get("source")
        if isinstance(raw_source, str) and raw_source.strip():
            cleaned_src = raw_source.strip()
            if cleaned_src in valid_provenances or cleaned_src.lower() in non_live_sources:
                canonical_prov = cleaned_src
            elif promote_legacy_dict_to_live:
                canonical_prov = provenance_live
        elif promote_legacy_dict_to_live and provenance:
            canonical_prov = provenance_live
    elif isinstance(provenance, str):
        cleaned = provenance.strip()
        if cleaned:
            canonical_prov = cleaned

    for mapping in (metadata, details, detail):
        if isinstance(mapping, Mapping):
            merged.update(dict(mapping))

    for flag in non_live_flags:
        if merged.get(flag):
            if canonical_prov == provenance_live or canonical_prov == provenance_unknown:
                canonical_prov = flag
            break

    return canonical_prov, merged


def score_capability(
    capability_id: str,
    kind: str,
    status: str,
    meta_text: str,
    ctx_tokens: set[str],
    ctx_blob: str,
    *,
    token_re: re.Pattern[str] = _DEFAULT_TOKEN_RE,
    stopwords: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Score a single capability entry against extracted task context tokens."""
    score = 0.0
    reasons: list[str] = []
    cap_lower = capability_id.lower()
    if (
        len(cap_lower) >= 2
        and cap_lower not in stopwords
        and re.search(rf"(?<![a-z0-9_]){re.escape(cap_lower)}(?![a-z0-9_])", ctx_blob)
    ):
        score += 5.0
        reasons.append("exact_id_match")

    id_tokens = tokenize_context(cap_lower, token_re=token_re, stopwords=stopwords)
    id_overlap = sorted(id_tokens & ctx_tokens)
    if id_overlap:
        score += 2.0 * len(id_overlap)
        reasons.append(f"id_tokens:{','.join(id_overlap[:4])}")

    meta_tokens = tokenize_context(meta_text, token_re=token_re, stopwords=stopwords) - id_tokens
    meta_overlap = sorted(meta_tokens & ctx_tokens)
    if meta_overlap:
        score += 1.0 * len(meta_overlap)
        reasons.append(f"context_tokens:{','.join(meta_overlap[:4])}")

    if status in ("enabled", "available"):
        score += 0.5
    elif status in ("degraded", "disabled"):
        score -= 1.0

    return {
        "capability_id": capability_id,
        "kind": kind,
        "status": status,
        "relevance_score": round(score, 2),
        "match_reasons": reasons,
    }


def parse_yaml_frontmatter(text: str) -> dict[str, str]:
    """Parse minimal YAML frontmatter (``name``, ``description``) using stdlib only."""
    if not text.startswith("---"):
        return {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    end_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}

    meta: dict[str, str] = {}
    i = 1
    while i < end_idx:
        raw_line = lines[i]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if ":" not in raw_line:
            i += 1
            continue
        key, raw_val = raw_line.split(":", 1)
        key = key.strip().lower()
        val = raw_val.strip()
        if val in {">", "|", ">-", "|-"}:
            folded: list[str] = []
            j = i + 1
            while j < end_idx:
                next_line = lines[j]
                if next_line.startswith((" ", "\t")) or not next_line.strip():
                    if next_line.strip():
                        folded.append(next_line.strip())
                    j += 1
                else:
                    break
            val = " ".join(folded).strip()
            i = j
        else:
            if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
                val = val[1:-1]
            i += 1
        if key in {"name", "description"} and val:
            meta[key] = " ".join(val.split())
    return meta
