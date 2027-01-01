"""Per-cone bi-temporal PPR memory, pheromone, and scar injector (<10ms).

Pure Python 3.10+ stdlib implementation (``python -I`` safe, zero external
dependencies, zero network or subprocess calls).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import threading
import time
from typing import Any
import uuid

from fractalpus.research.bitemporal_pyramid import (
    BiTemporalHypergraph,
    BiTemporalRecord,
    _parse_timestamp,
    normalize_bitemporal_record,
)
from fractalpus.stigmergic_board.pheromone import Pheromone
from fractalpus.stigmergic_board.privacy import sanitize_public_text


@dataclass
class PheromoneEntry:
    """Minimal decaying pheromone record for read-only cone injection."""

    key: str
    kind: str
    strength: float
    deposited_at: float
    agent_id: str = "system"
    reason: str = ""
    ttl_s: float | None = None

    def decayed_strength(self, now: float, decay_rate: float) -> float:
        dt = max(0.0, float(now) - float(self.deposited_at))
        if self.ttl_s is not None and dt >= self.ttl_s:
            return 0.0
        return float(self.strength) * math.exp(-float(decay_rate) * dt)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PheromoneEntry:
        return cls(
            key=str(data["key"]),
            kind=str(data["kind"]),
            strength=float(data["strength"]),
            deposited_at=float(data["deposited_at"]),
            agent_id=str(data.get("agent_id", "system")),
            reason=str(data.get("reason", "")),
            ttl_s=float(data["ttl_s"]) if data.get("ttl_s") is not None else None,
        )

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except Exception:  # pragma: no cover - fallback when config_loader lacks slug or python -I
    MODEL_SLUG_JEV_1_16_0 = "jev-1.16.0"

__all__ = [
    "CANONICAL_UNVERIFIED_TRUST_TIER",
    "CAPABILITY_ID",
    "CONE_HEADER",
    "MAX_CONE_INJECTION_CHARS",
    "TARGET_LATENCY_MS",
    "TIER0_CONE_MAX_CHARS",
    "UNVERIFIED_TRUST_TIERS",
    "ConeInjectionResult",
    "ScarTrustTier",
    "assemble_cone_block_s0",
    "build_cone_ledger_records",
    "extract_owned_globs",
    "inject_cone_memory",
    "inject_tier0_cone",
    "is_unverified_trust_tier",
    "main",
    "normalize_scar_trust_tier",
    "rerank_scars_with_jev",
    "resolve_cone_injection_max_chars",
    "resolve_memory_cone_s0_binary",
]

MAX_CONE_INJECTION_CHARS: int = 8192
TIER0_CONE_MAX_CHARS: int = 600
TARGET_LATENCY_MS: float = 10.0
CONE_HEADER: str = "[Cone Memory & Pheromones]"
CAPABILITY_ID: str = "memory_cone_injector"
_CONE_INJECTION_MAX_CHARS_ENV: str = "FRACTALPUS_CONE_INJECTION_MAX_CHARS"


class ScarTrustTier(str, Enum):
    """Canonical scar trust tiers shared across scar compiler and cone injector."""

    RECEIPT_VERIFIED = "receipt_verified"
    UNVERIFIED_NOTE = "unverified_note"
    LEGACY_UNVERIFIED = "unverified"


CANONICAL_UNVERIFIED_TRUST_TIER: str = ScarTrustTier.UNVERIFIED_NOTE.value
UNVERIFIED_TRUST_TIERS: frozenset[str] = frozenset(
    {
        ScarTrustTier.UNVERIFIED_NOTE.value,
        ScarTrustTier.LEGACY_UNVERIFIED.value,
    }
)


def normalize_scar_trust_tier(raw: Any) -> str:
    """Normalize a raw ``trust_tier`` string into canonical graveyard vocabulary."""
    if raw is None:
        return ""
    norm = str(raw).strip().lower()
    if norm in UNVERIFIED_TRUST_TIERS:
        return CANONICAL_UNVERIFIED_TRUST_TIER
    return norm


def is_unverified_trust_tier(raw: Any) -> bool:
    """Return True when *raw* matches any canonical or legacy unverified tier."""
    return normalize_scar_trust_tier(raw) == CANONICAL_UNVERIFIED_TRUST_TIER


def _parse_positive_int(raw: Any) -> int | None:
    """Parse a strictly positive non-bool integer, or return None."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            val = int(text)
        except ValueError:
            return None
        return val if val > 0 else None
    return None


def _extract_max_chars_from_config(cfg: Mapping[str, Any]) -> int | None:
    """Look up cone injection max chars in a config mapping."""
    mem = cfg.get("memory")
    if isinstance(mem, Mapping):
        val = _parse_positive_int(mem.get("max_cone_injection_chars"))
        if val is not None:
            return val
    injector = cfg.get("memory_cone_injector")
    if isinstance(injector, Mapping):
        val = _parse_positive_int(injector.get("max_chars"))
        if val is not None:
            return val
    for key in ("max_cone_injection_chars", "cone_injection_max_chars"):
        val = _parse_positive_int(cfg.get(key))
        if val is not None:
            return val
    return None


def resolve_cone_injection_max_chars(
    repo_root: str | Path | None = None,
    *,
    ops_dir: str | Path | None = None,
    config: Mapping[str, Any] | None = None,
) -> int:
    """Resolve the cone injection character budget from env, config, or default."""
    env_val = _parse_positive_int(os.environ.get(_CONE_INJECTION_MAX_CHARS_ENV))
    if env_val is not None:
        return env_val

    if config is not None and isinstance(config, Mapping):
        cfg_val = _extract_max_chars_from_config(config)
        if cfg_val is not None:
            return cfg_val

    resolved_ops: Path | None = None
    if ops_dir is not None:
        resolved_ops = Path(ops_dir)
    elif repo_root is not None:
        resolved_ops = Path(repo_root) / ".ops"

    if resolved_ops is not None:
        for filename in ("fractalpus.local.json", "fractalpus.json"):
            cfg_path = resolved_ops / filename
            if not cfg_path.is_file():
                continue
            try:
                raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if isinstance(raw_cfg, Mapping):
                cfg_val = _extract_max_chars_from_config(raw_cfg)
                if cfg_val is not None:
                    return cfg_val

    return MAX_CONE_INJECTION_CHARS

_BOARD_SUBDIR = "fractalpus_stigmergy"
_DB_FILENAME = "board.sqlite3"
_DEFAULT_JSON_PHEROMONE_DECAY = 0.05

_INACTIVE_STATUS_VALUES: frozenset[str] = frozenset(
    {"retired", "inactive", "archived", "superseded", "revoked"}
)
_GENERIC_TOKENS: frozenset[str] = frozenset(
    {
        "py", "md", "txt", "json", "jsonl", "yaml", "yml", "toml", "cfg", "ini",
        "ts", "tsx", "js", "jsx", "css", "html", "sh", "ps1", "bat", "sql",
        "src", "lib", "app", "pkg", "bin", "tests", "test", "spec", "docs",
        "fractalpus", "scripts", "hooks", "ops", "init", "main", "index",
        "utils", "util", "common", "core", "base", "helpers", "helper",
    }
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SAFE_CID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_GLOB_META_RE = re.compile(r"[*?\[\]]")
_TOKEN_SPLIT_RE = re.compile(r"[^a-zA-Z0-9]+")
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_OWNED_GLOBS_LINE_RE = re.compile(r"(?i)^\s*[-*]?\s*owned[_\s-]*globs\s*[:=]\s*(.+?)\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+(.+?)\s*$")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_FILE_LINE_SUFFIX_RE = re.compile(r":\d+(?::\d+)?$")

_SCAR_KINDS: frozenset[str] = frozenset({"causal_scar", "harvested_scar", "scar"})

# Process-local cache keyed by resolved ops_dir string.
_CACHE_LOCK = threading.Lock()


@dataclass
class _CachedOpsState:
    signature: tuple[tuple[str, int, int], ...]
    hypergraph: BiTemporalHypergraph
    records_by_id: dict[str, BiTemporalRecord]
    scar_ids: frozenset[str]
    revoked_record_ids: frozenset[str]
    json_pheromones: tuple[PheromoneEntry, ...]
    ppr_cache: dict[tuple[Any, ...], Any]


_OPS_CACHE: dict[str, _CachedOpsState] = {}
_SQLITE_CACHE: dict[str, tuple[tuple[int, int, int, int], tuple[dict[str, Any], ...]]] = {}
_REVOCATION_CACHE: dict[
    str,
    tuple[tuple[tuple[str, int, int], ...], frozenset[str], frozenset[str], dict[str, str], bool],
] = {}
_REVOCATION_REL_PATHS: tuple[Path, ...] = (
    Path("capsule_ledger.json"),
    Path("capsule_ledger.jsonl"),
    Path("capsules") / "ledger.json",
    Path("capsules") / "ledger.jsonl",
    Path("capsules") / "revoked.json",
    Path("revoked_capsules.json"),
)
_NATIVE_OPT_OUT_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_NATIVE_MAX_BUDGET_CHARS: int = 8192
_WIN32_NO_WINDOW: int = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
)
_PLUGIN_ROOT: Path = Path(__file__).resolve().parent.parent
_MEMORY_CONE_S0_BIN_ENV: str = "FRACTALPUS_MEMORY_CONE_S0_BIN"
_MEMORY_CONE_S0_REL_CANDIDATES: tuple[str, ...] = (
    "fractalpus-native/memory_cone_s0/target/release",
    "fractalpus-native/memory_cone_s0/target/debug",
    "fractalpus-native/target/release",
    ".ops/native",
)


def _memory_cone_s0_filenames() -> tuple[str, ...]:
    if os.name == "nt":
        return ("memory_cone_s0.exe", "memory_cone_s0")
    return ("memory_cone_s0", "memory_cone_s0.exe")


def resolve_memory_cone_s0_binary(repo_root: str | Path | None = None) -> Path | None:
    """Resolve the Pure-Blood S0 ``memory_cone_s0`` binary, or return ``None``."""
    if (
        os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower()
        in _NATIVE_OPT_OUT_TRUTHY
    ):
        return None

    env_override = os.environ.get(_MEMORY_CONE_S0_BIN_ENV)
    if env_override is not None and env_override.strip():
        candidate = Path(env_override.strip()).expanduser()
        if candidate.is_file():
            try:
                return candidate.resolve()
            except OSError:
                return candidate
        return None

    roots: list[Path] = []
    if repo_root is not None:
        roots.append(Path(repo_root))
    if _PLUGIN_ROOT not in roots:
        roots.append(_PLUGIN_ROOT)

    for root in roots:
        for rel_dir in _MEMORY_CONE_S0_REL_CANDIDATES:
            for filename in _memory_cone_s0_filenames():
                candidate = root / rel_dir / filename
                if candidate.is_file():
                    try:
                        return candidate.resolve()
                    except OSError:
                        return candidate

    return None


def _assemble_cone_block_python(
    header: str,
    globs: list[str],
    items: list[str],
    max_chars: int,
    fallback_reason: str,
) -> dict[str, Any]:
    lines: list[str] = [header]
    if globs:
        lines.append(f"globs: {', '.join(globs)}")
    for item in items:
        lines.append(f"- {item}")
    raw_block = "\n".join(lines)
    if max_chars <= 0:
        block = ""
        truncated = bool(raw_block)
    elif len(raw_block) > max_chars:
        block = raw_block[:max_chars]
        truncated = True
    else:
        block = raw_block
        truncated = False
    return {
        "ok": True,
        "engine": "python_fallback",
        "native_used": False,
        "globs": list(globs),
        "block": block,
        "truncated": truncated,
        "char_count": len(block),
        "fallback_reason": fallback_reason,
    }


def assemble_cone_block_s0(
    header: str,
    globs: Sequence[str],
    items: Sequence[str],
    *,
    max_chars: int = MAX_CONE_INJECTION_CHARS,
    repo_root: str | Path | None = None,
    timeout_s: float = 1.0,
) -> dict[str, Any]:
    """Assemble a cone block via Pure-Blood S0 ``memory_cone_s0``, falling back to Python."""
    header_str = str(header)
    budget = max(0, int(max_chars))
    seen_globs: set[str] = set()
    glob_list: list[str] = []
    for raw_g in globs:
        norm_g = _normalize_single_glob(str(raw_g))
        if norm_g is not None and norm_g not in seen_globs:
            seen_globs.add(norm_g)
            glob_list.append(norm_g)
    item_list = [str(i).strip() for i in items if str(i).strip()]

    if (
        os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower()
        in _NATIVE_OPT_OUT_TRUTHY
    ):
        return _assemble_cone_block_python(
            header_str, glob_list, item_list, budget, "native_blood_disabled"
        )

    bin_path = resolve_memory_cone_s0_binary(repo_root=repo_root)
    if bin_path is None:
        return _assemble_cone_block_python(
            header_str, glob_list, item_list, budget, "memory_cone_s0_not_found"
        )

    cmd = [
        str(bin_path),
        "assemble-cone",
        header_str,
        str(budget),
        ",".join(glob_list),
        "|".join(item_list),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=timeout_s,
            creationflags=_WIN32_NO_WINDOW,
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed fallback to Python
        return _assemble_cone_block_python(
            header_str,
            glob_list,
            item_list,
            budget,
            f"native_error:{type(exc).__name__}:{exc}",
        )

    if proc.returncode != 0:
        return _assemble_cone_block_python(
            header_str,
            glob_list,
            item_list,
            budget,
            f"native_exit:{proc.returncode}",
        )

    stdout = (proc.stdout or "").strip()
    if not stdout:
        return _assemble_cone_block_python(
            header_str, glob_list, item_list, budget, "native_empty_stdout"
        )

    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return _assemble_cone_block_python(
            header_str,
            glob_list,
            item_list,
            budget,
            f"native_invalid_json:{exc.msg}",
        )

    if not isinstance(parsed, dict) or "block" not in parsed:
        return _assemble_cone_block_python(
            header_str, glob_list, item_list, budget, "native_invalid_payload"
        )

    block = str(parsed.get("block", ""))
    out_globs = (
        [str(g) for g in parsed["globs"]]
        if isinstance(parsed.get("globs"), list)
        else list(glob_list)
    )
    truncated = bool(parsed.get("truncated", False))
    char_count = (
        int(parsed["char_count"])
        if isinstance(parsed.get("char_count"), int) and not isinstance(parsed.get("char_count"), bool)
        else len(block)
    )
    return {
        "ok": True,
        "engine": "blood_s0",
        "native_used": True,
        "globs": out_globs,
        "block": block,
        "truncated": truncated,
        "char_count": char_count,
    }


@dataclass(frozen=True)
class ConeInjectionResult:
    """Result of a per-cone memory, pheromone, and scar injection query."""

    block: str
    owned_globs: tuple[str, ...]
    ppr_hits: tuple[dict[str, Any], ...]
    pheromone_hits: tuple[dict[str, Any], ...]
    scar_hits: tuple[dict[str, Any], ...]
    elapsed_ms: float
    cache_hit: bool
    ledger_recorded: bool
    effective: bool
    engine: str = "python_fallback"
    native_used: bool = False
    fallback_reason: str | None = None
    binary_sha256: str | None = None
    revoked_dropped: int = 0
    max_chars_effective: int = MAX_CONE_INJECTION_CHARS
    jev_rerank_used: bool = False
    jev_fallback_reason: str | None = None
    digest_sha256: str = ""
    deduped_suppressed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "block": self.block,
            "owned_globs": list(self.owned_globs),
            "ppr_hits": [dict(h) for h in self.ppr_hits],
            "pheromone_hits": [dict(h) for h in self.pheromone_hits],
            "scar_hits": [dict(h) for h in self.scar_hits],
            "elapsed_ms": round(float(self.elapsed_ms), 3),
            "cache_hit": bool(self.cache_hit),
            "ledger_recorded": bool(self.ledger_recorded),
            "effective": bool(self.effective),
            "engine": self.engine,
            "native_used": bool(self.native_used),
            "fallback_reason": self.fallback_reason,
            "binary_sha256": self.binary_sha256,
            "revoked_dropped": int(self.revoked_dropped),
            "max_chars_effective": int(self.max_chars_effective),
            "jev_rerank_used": bool(self.jev_rerank_used),
            "jev_fallback_reason": self.jev_fallback_reason,
            "digest_sha256": self.digest_sha256,
            "deduped_suppressed": bool(self.deduped_suppressed),
        }


# ---------------------------------------------------------------------------
# Path & Glob Normalization / Extraction
# ---------------------------------------------------------------------------


def _normalize_single_glob(raw: str) -> str | None:
    """Normalize a candidate repo-relative POSIX glob or reject unsafe paths."""
    if not raw:
        return None
    text = str(raw).strip().strip("`'\"(),;")
    if not text:
        return None
    # Strip trailing prose after whitespace only if the whole string isn't a path
    if " " in text or "\t" in text:
        return None
    # Reject absolute paths (POSIX root, Windows drive, UNC)
    if text.startswith("/") or text.startswith("\\\\") or _WINDOWS_DRIVE_RE.match(text):
        return None
    posix = text.replace("\\", "/")
    if posix.startswith("//"):
        return None
    while posix.startswith("./"):
        posix = posix[2:]
    posix = re.sub(r"/{2,}", "/", posix).strip("/")
    if not posix:
        return None
    parts = posix.split("/")
    if any(part == ".." for part in parts):
        return None
    # Collapse redundant "." segments
    clean_parts = [p for p in parts if p and p != "."]
    if not clean_parts:
        return None
    normalized = "/".join(clean_parts)
    if normalized.startswith("/") or ".." in PurePosixPath(normalized).parts:
        return None
    return normalized


def _split_inline_globs(value: str) -> list[str]:
    """Extract glob candidates from a single line (comma/space/backtick separated)."""
    code_hits = _INLINE_CODE_RE.findall(value)
    if code_hits:
        candidates: list[str] = []
        for item in code_hits:
            for part in item.split(","):
                candidates.append(part.strip())
        return candidates
    cleaned = value.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, list):
                return [str(x) for x in parsed if isinstance(x, str)]
        except json.JSONDecodeError:
            cleaned = cleaned[1:-1]
    out: list[str] = []
    for chunk in re.split(r"[,;]+", cleaned):
        tok = chunk.strip()
        if not tok:
            continue
        if " " in tok:
            out.extend(tok.split())
        else:
            out.append(tok)
    return out


def _extract_globs_from_markdown(text: str) -> list[str]:
    """Extract globs from ``## ... Owned Globs ...`` sections or ``owned_globs:`` lines."""
    found: list[str] = []
    in_owned_section = False
    section_level = 0
    for line in text.splitlines():
        heading = _MD_HEADING_RE.match(line)
        if heading:
            level = len(line) - len(line.lstrip("#"))
            title = heading.group(1).strip().lower()
            if "owned glob" in title or "owned_glob" in title:
                in_owned_section = True
                section_level = level
                continue
            if in_owned_section and level <= section_level:
                in_owned_section = False
        line_match = _OWNED_GLOBS_LINE_RE.match(line)
        if line_match:
            found.extend(_split_inline_globs(line_match.group(1)))
            continue
        if in_owned_section:
            bullet = _BULLET_RE.match(line)
            if bullet:
                body = bullet.group(1)
                code_hits = _INLINE_CODE_RE.findall(body)
                if code_hits:
                    found.extend(code_hits)
                else:
                    first_tok = body.split()[0] if body.split() else ""
                    if first_tok:
                        found.append(first_tok)
            else:
                code_hits = _INLINE_CODE_RE.findall(line)
                if code_hits:
                    found.extend(code_hits)
    return found


def _safe_cid(cid: str) -> str:
    return _SAFE_CID_RE.sub("_", cid.strip()).strip("._")


def _extract_globs_from_shift_card(
    repo_root: Path,
    card_path: Path,
) -> list[str]:
    if not card_path.is_file():
        return []
    try:
        data = json.loads(card_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, Mapping):
        return []
    found: list[str] = []
    raw_globs = data.get("owned_globs")
    if isinstance(raw_globs, str):
        found.extend(_split_inline_globs(raw_globs))
    elif isinstance(raw_globs, Sequence):
        found.extend(str(x) for x in raw_globs if isinstance(x, str))

    brief_ref = data.get("brief_file")
    if isinstance(brief_ref, str) and brief_ref.strip():
        brief_candidate = Path(brief_ref.strip())
        if not brief_candidate.is_absolute():
            brief_candidate = repo_root / brief_candidate
        if brief_candidate.is_file():
            try:
                brief_text = brief_candidate.read_text(encoding="utf-8", errors="replace")
                found.extend(_extract_globs_from_markdown(brief_text))
            except OSError:
                pass
    return found


def extract_owned_globs(
    repo_root: str | Path,
    *,
    owned_globs: Sequence[str] | str | None = None,
    conversation_id: str | None = None,
    shift_card_path: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    pcp_context: str = "",
) -> tuple[str, ...]:
    """Extract, normalize, and deduplicate repo-relative owned globs."""
    root = Path(repo_root)
    raw_candidates: list[str] = []

    if isinstance(owned_globs, str):
        raw_candidates.extend(_split_inline_globs(owned_globs))
    elif owned_globs is not None:
        for item in owned_globs:
            if isinstance(item, str):
                raw_candidates.append(item)

    if shift_card_path is not None:
        raw_candidates.extend(_extract_globs_from_shift_card(root, Path(shift_card_path)))
    elif conversation_id:
        safe = _safe_cid(conversation_id)
        if safe:
            if shifts_dir is not None:
                raw_candidates.extend(
                    _extract_globs_from_shift_card(root, Path(shifts_dir) / f"{safe}.json")
                )
            else:
                raw_candidates.extend(
                    _extract_globs_from_shift_card(root, root / ".ops" / "shifts" / f"{safe}.json")
                )

    if pcp_context:
        raw_candidates.extend(_extract_globs_from_markdown(pcp_context))

    seen: set[str] = set()
    normalized: list[str] = []
    for cand in raw_candidates:
        norm = _normalize_single_glob(cand)
        if norm is not None and norm not in seen:
            seen.add(norm)
            normalized.append(norm)
    return tuple(normalized)


# ---------------------------------------------------------------------------
# Cone Scope Descriptor & Matching
# ---------------------------------------------------------------------------


def _glob_static_prefix(glob_pat: str) -> str:
    """Return the static leading path prefix before any glob wildcard."""
    parts = glob_pat.split("/")
    static: list[str] = []
    for part in parts:
        if _GLOB_META_RE.search(part):
            break
        static.append(part)
    if static:
        return "/".join(static)
    return ""


def _ancestor_scopes(scope: str) -> list[str]:
    parts = scope.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


@dataclass(frozen=True)
class _ConeProfile:
    globs: tuple[str, ...]
    prefixes: tuple[str, ...]
    ancestor_prefixes: tuple[str, ...]
    tokens: tuple[str, ...]
    token_set: frozenset[str]
    query_text: str


def _build_cone_profile(owned_globs: Sequence[str], task_context: str) -> _ConeProfile:
    prefixes_ordered: list[str] = []
    prefixes_seen: set[str] = set()
    ancestors_seen: set[str] = set()
    ancestors_ordered: list[str] = []
    all_raw_tokens: list[str] = []
    specific_tokens: list[str] = []
    specific_seen: set[str] = set()

    for g in owned_globs:
        prefix = _glob_static_prefix(g)
        if prefix and prefix not in prefixes_seen:
            prefixes_seen.add(prefix)
            prefixes_ordered.append(prefix)
            for anc in _ancestor_scopes(prefix):
                if anc and anc not in ancestors_seen:
                    ancestors_seen.add(anc)
                    ancestors_ordered.append(anc)
        # Also strip trailing file extension for stem matching on exact file globs
        for part in g.split("/"):
            if _GLOB_META_RE.search(part):
                # Keep non-wildcard sub-tokens if meaningful
                cleaned_part = _GLOB_META_RE.sub(" ", part)
            else:
                cleaned_part = part
            for tok in _TOKEN_SPLIT_RE.split(cleaned_part.lower()):
                if len(tok) < 2:
                    continue
                all_raw_tokens.append(tok)
                if tok not in _GENERIC_TOKENS and tok not in specific_seen and len(tok) >= 3:
                    specific_seen.add(tok)
                    specific_tokens.append(tok)

    # Include bounded non-generic task_context tokens only for query/recall boost
    task_specific: list[str] = []
    if task_context:
        for tok in _TOKEN_SPLIT_RE.split(task_context[:2048].lower()):
            if len(tok) >= 3 and tok not in _GENERIC_TOKENS and tok not in specific_seen:
                specific_seen.add(tok)
                task_specific.append(tok)
                if len(task_specific) >= 24:
                    break

    chosen_tokens = tuple(specific_tokens) if specific_tokens else tuple(
        dict.fromkeys(t for t in all_raw_tokens if len(t) >= 3)
    )
    query_parts = list(owned_globs) + list(chosen_tokens) + task_specific
    if task_context and not owned_globs and not query_parts:
        query_parts.append(task_context[:256])

    return _ConeProfile(
        globs=tuple(owned_globs),
        prefixes=tuple(prefixes_ordered),
        ancestor_prefixes=tuple(ancestors_ordered),
        tokens=chosen_tokens,
        token_set=frozenset(chosen_tokens),
        query_text=" ".join(query_parts),
    )


def _paths_overlap(candidate_raw: str, profile: _ConeProfile) -> bool:
    """Return True if a declared path/glob/scope overlaps the queried cone."""
    norm = _FILE_LINE_SUFFIX_RE.sub("", str(candidate_raw).strip().replace("\\", "/"))
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.strip("/")
    if not norm:
        return False
    norm_low = norm.lower()
    cand_prefix = _glob_static_prefix(norm_low)

    for g in profile.globs:
        g_low = g.lower()
        if norm_low == g_low:
            return True
        if fnmatch.fnmatchcase(norm_low, g_low) or fnmatch.fnmatchcase(g_low, norm_low):
            return True
        g_prefix = _glob_static_prefix(g_low)
        if g_prefix:
            if norm_low == g_prefix or norm_low.startswith(g_prefix + "/"):
                return True
            if g_prefix.startswith(norm_low + "/"):
                return True
        if cand_prefix:
            if g_low == cand_prefix or g_low.startswith(cand_prefix + "/"):
                return True
            if g_prefix and (cand_prefix.startswith(g_prefix + "/") or g_prefix.startswith(cand_prefix + "/")):
                return True

    for p in profile.prefixes:
        p_low = p.lower()
        if norm_low == p_low or norm_low.startswith(p_low + "/") or p_low.startswith(norm_low + "/"):
            return True
        if cand_prefix and (
            cand_prefix == p_low
            or cand_prefix.startswith(p_low + "/")
            or p_low.startswith(cand_prefix + "/")
        ):
            return True
    return False


def _extract_declared_scopes(payload: Mapping[str, Any]) -> list[str]:
    """Extract explicit path/glob/scope declarations from a record payload."""
    declared: list[str] = []
    for key in ("globs", "owned_globs"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            declared.append(val.strip())
        elif isinstance(val, (list, tuple)):
            for item in val:
                if item and str(item).strip():
                    declared.append(str(item).strip())
    for key in ("scope", "file_line", "path", "file"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            declared.append(val.strip())
    return declared


def _record_matches_cone(rec: BiTemporalRecord, profile: _ConeProfile) -> bool:
    """Strictly determine whether *rec* belongs to *profile*'s cone."""
    if not profile.globs:
        return True

    declared = _extract_declared_scopes(rec.payload)
    if declared:
        return any(_paths_overlap(d, profile) for d in declared)

    # No explicit scope/glob/file_line declared: match against cone prefixes/tokens.
    haystack_tokens: set[str] = set()
    for ent in rec.entities:
        ent_low = ent.lower()
        if "/" in ent_low and _paths_overlap(ent_low, profile):
            return True
        for tok in _TOKEN_SPLIT_RE.split(ent_low):
            if len(tok) >= 3:
                haystack_tokens.add(tok)
    for tag in rec.tags:
        tag_low = tag.lower()
        if "/" in tag_low and _paths_overlap(tag_low, profile):
            return True
        for tok in _TOKEN_SPLIT_RE.split(tag_low):
            if len(tok) >= 3:
                haystack_tokens.add(tok)
    for tok in _TOKEN_SPLIT_RE.split(rec.summary.lower()):
        if len(tok) >= 3:
            haystack_tokens.add(tok)

    if profile.token_set and (profile.token_set & haystack_tokens):
        return True
    return False


def _pheromone_scope_matches_cone(scope: str, profile: _ConeProfile) -> bool:
    if not profile.globs:
        return True
    return _paths_overlap(scope, profile)


def _json_pheromone_matches_cone(entry: PheromoneEntry, profile: _ConeProfile) -> bool:
    if not profile.globs:
        return True
    key_norm = entry.key.replace("\\", "/")
    if "/" in key_norm and _paths_overlap(key_norm, profile):
        return True
    key_tokens = {tok for tok in _TOKEN_SPLIT_RE.split(key_norm.lower()) if len(tok) >= 3}
    if profile.token_set and (profile.token_set & key_tokens):
        return True
    reason_tokens = {tok for tok in _TOKEN_SPLIT_RE.split(entry.reason.lower()) if len(tok) >= 3}
    if profile.token_set and (profile.token_set & reason_tokens):
        return True
    return False


# ---------------------------------------------------------------------------
# Pure-Python Board Resolution (ZERO subprocess git calls)
# ---------------------------------------------------------------------------


def _resolve_git_common_dir_pure(base: Path) -> Path | None:
    """Resolve the Git common directory without spawning subprocesses."""
    resolved = base.resolve()
    for parent in (resolved, *resolved.parents):
        dot_git = parent / ".git"
        try:
            if dot_git.is_dir():
                return dot_git.resolve()
            if dot_git.is_file():
                content = dot_git.read_text(encoding="utf-8", errors="replace").strip()
                if not content.startswith("gitdir:"):
                    return None
                gitdir_raw = content.split(":", 1)[1].strip()
                if not gitdir_raw:
                    return None
                gitdir = Path(gitdir_raw)
                if not gitdir.is_absolute():
                    gitdir = (parent / gitdir).resolve()
                else:
                    gitdir = gitdir.resolve()
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    common_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                    if common_raw:
                        common = Path(common_raw)
                        if not common.is_absolute():
                            return (gitdir / common).resolve()
                        return common.resolve()
                return gitdir
        except (OSError, ValueError):
            return None
    return None


def _resolve_board_db_path(
    repo_root: Path,
    ops_dir: Path,
    board_dir: str | Path | None,
) -> Path | None:
    """Resolve ``board.sqlite3`` without touching env vars or global config."""
    if board_dir is not None:
        candidate = Path(board_dir) / _DB_FILENAME
        return candidate if candidate.is_file() else None

    git_common = _resolve_git_common_dir_pure(repo_root)
    if git_common is not None:
        candidate = git_common / _BOARD_SUBDIR / _DB_FILENAME
        if candidate.is_file():
            return candidate

    fallback = ops_dir / _BOARD_SUBDIR / _DB_FILENAME
    return fallback if fallback.is_file() else None


# ---------------------------------------------------------------------------
# Eligibility & Bi-Temporal Filtering
# ---------------------------------------------------------------------------


def _is_structurally_eligible(payload: Mapping[str, Any]) -> bool:
    """Exclude permanently inactive, retired, or unverified records."""
    if payload.get("active") is False:
        return False
    if payload.get("receipt_verified") is False:
        return False
    for key in ("status", "state", "antibody_state"):
        val = payload.get(key)
        if val is not None and str(val).strip().lower() in _INACTIVE_STATUS_VALUES:
            return False
    if is_unverified_trust_tier(payload.get("trust_tier")):
        return False
    return True


def _is_valid_at_time(rec: BiTemporalRecord, eval_ts: float, *, as_of_given: bool) -> bool:
    """Enforce bi-temporal validity plus optional ``valid_to`` / ``expires_utc``."""
    payload = rec.payload
    if not _is_structurally_eligible(payload):
        return False

    if not as_of_given:
        if rec.superseded_by:
            return False
        if rec.t_invalid is not None:
            return False
        if payload.get("invalid_at") not in (None, ""):
            return False
    else:
        valid_ts = _parse_timestamp(rec.t_valid)
        if valid_ts is not None and eval_ts < valid_ts:
            return False
        invalid_ts = _parse_timestamp(rec.t_invalid)
        if invalid_ts is not None and eval_ts >= invalid_ts:
            return False

    for exp_key in ("valid_to", "expires_utc"):
        raw_exp = payload.get(exp_key)
        if raw_exp not in (None, ""):
            try:
                exp_ts = _parse_timestamp(raw_exp)
            except ValueError:
                continue
            if exp_ts is not None and eval_ts >= exp_ts:
                return False

    return True


def _is_scar_record(rec: BiTemporalRecord, scar_ids: frozenset[str]) -> bool:
    return rec.record_id in scar_ids or rec.kind.lower() in _SCAR_KINDS


# ---------------------------------------------------------------------------
# ProofCarryingCapsule Revocation Checking (pure-stdlib, cached)
# ---------------------------------------------------------------------------


def _extract_signer_key_id(cap_obj: Mapping[str, Any]) -> str | None:
    sig = cap_obj.get("signature")
    if isinstance(sig, Mapping) and isinstance(sig.get("key_id"), str) and sig["key_id"].strip():
        return sig["key_id"].strip()
    kid = cap_obj.get("key_id")
    if isinstance(kid, str) and kid.strip():
        return kid.strip()
    return None


def _load_disk_revocations(
    ops_dir: Path,
) -> tuple[frozenset[str], frozenset[str], dict[str, str], bool, tuple[tuple[str, int, int], ...]]:
    """Read revoked capsule/key IDs & signer map from ``.ops`` ledger files (fail-closed)."""
    sigs: list[tuple[str, int, int]] = []
    present: list[Path] = []
    for rel in _REVOCATION_REL_PATHS:
        cand = ops_dir / rel
        sig = _stat_sig(cand)
        if sig is not None:
            sigs.append(sig)
            present.append(cand)
    sig_tuple = tuple(sorted(sigs, key=lambda item: item[0]))
    cache_key = str(ops_dir.resolve())
    with _CACHE_LOCK:
        cached = _REVOCATION_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig_tuple:
            return cached[1], cached[2], cached[3], cached[4], sig_tuple

    revoked_cids: set[str] = set()
    revoked_kids: set[str] = set()
    signer_map: dict[str, str] = {}
    corrupt = False
    for path in present:
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            corrupt = True
            continue
        if not text:
            corrupt = True
            continue
        if path.suffix.lower() == ".jsonl":
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    corrupt = True
                    continue
                if not isinstance(row, Mapping):
                    corrupt = True
                    continue
                cap_obj = row.get("capsule")
                cid_val = ""
                if isinstance(cap_obj, Mapping):
                    cid_val = str(cap_obj.get("capsule_id") or "").strip()
                    kid = _extract_signer_key_id(cap_obj)
                    if cid_val and kid:
                        signer_map[cid_val] = kid
                elif row.get("capsule_id"):
                    cid_val = str(row["capsule_id"]).strip()
                if "revoked" in row and not isinstance(row["revoked"], bool):
                    corrupt = True
                elif row.get("revoked") is True and cid_val:
                    revoked_cids.add(cid_val)
                if "revoked_key_ids" in row:
                    raw_rk = row.get("revoked_key_ids")
                    if isinstance(raw_rk, (list, tuple)) and all(isinstance(k, str) for k in raw_rk):
                        revoked_kids.update(k for k in raw_rk if k)
                    else:
                        corrupt = True
        else:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                corrupt = True
                continue
            if isinstance(data, list):
                if all(isinstance(cid, str) for cid in data):
                    revoked_cids.update(cid for cid in data if cid)
                else:
                    corrupt = True
            elif isinstance(data, Mapping):
                for field in ("revoked", "revoked_capsule_ids"):
                    if field in data:
                        vals = data[field]
                        if isinstance(vals, (list, tuple)) and all(isinstance(cid, str) for cid in vals):
                            revoked_cids.update(cid for cid in vals if cid)
                        else:
                            corrupt = True
                if "revoked_key_ids" in data:
                    rk_vals = data["revoked_key_ids"]
                    if isinstance(rk_vals, (list, tuple)) and all(isinstance(k, str) for k in rk_vals):
                        revoked_kids.update(k for k in rk_vals if k)
                    else:
                        corrupt = True
                capsules_map = data.get("capsules")
                if isinstance(capsules_map, Mapping):
                    for cid, cap_obj in capsules_map.items():
                        if isinstance(cap_obj, Mapping):
                            kid = _extract_signer_key_id(cap_obj)
                            if kid:
                                signer_map[str(cid)] = kid
            else:
                corrupt = True

    cids_f = frozenset(revoked_cids)
    kids_f = frozenset(revoked_kids)
    with _CACHE_LOCK:
        _REVOCATION_CACHE[cache_key] = (sig_tuple, cids_f, kids_f, signer_map, corrupt)
    return cids_f, kids_f, signer_map, corrupt, sig_tuple


def _merge_revocation_state(
    ops_dir: Path,
    *,
    trust_policy: Any = None,
    capsule_ledger: Any = None,
    revoked_capsule_ids: Sequence[str] | frozenset[str] | None = None,
    revoked_key_ids: Sequence[str] | frozenset[str] | None = None,
) -> tuple[frozenset[str], frozenset[str], dict[str, str], bool, tuple[Any, ...]]:
    disk_cids, disk_kids, disk_signers, corrupt, disk_sig = _load_disk_revocations(ops_dir)
    cids = set(disk_cids)
    kids = set(disk_kids)
    signer_map = dict(disk_signers)
    if revoked_capsule_ids:
        cids.update(str(x) for x in revoked_capsule_ids if x)
    if revoked_key_ids:
        kids.update(str(x) for x in revoked_key_ids if x)
    if trust_policy is not None:
        tp_cids = getattr(trust_policy, "revoked_capsule_ids", ())
        tp_kids = getattr(trust_policy, "revoked_key_ids", ())
        if isinstance(tp_cids, Sequence) and not isinstance(tp_cids, (str, bytes)):
            cids.update(str(x) for x in tp_cids if x)
        if isinstance(tp_kids, Sequence) and not isinstance(tp_kids, (str, bytes)):
            kids.update(str(x) for x in tp_kids if x)
    ledger_revoked_attr = getattr(capsule_ledger, "_revoked", None)
    if isinstance(ledger_revoked_attr, (set, frozenset, list, tuple)):
        cids.update(str(x) for x in ledger_revoked_attr if x)
    ledger_caps_attr = getattr(capsule_ledger, "_capsules", None)
    if isinstance(ledger_caps_attr, Mapping):
        for cid, cap in ledger_caps_attr.items():
            sig = getattr(cap, "signature", None)
            if isinstance(sig, Mapping) and isinstance(sig.get("key_id"), str) and sig["key_id"].strip():
                signer_map[str(cid)] = sig["key_id"].strip()
    cids_f = frozenset(cids)
    kids_f = frozenset(kids)
    rev_key: tuple[Any, ...] = (
        disk_sig,
        corrupt,
        tuple(sorted(cids_f)),
        tuple(sorted(kids_f)),
        tuple(sorted(signer_map.items())),
        id(capsule_ledger) if capsule_ledger is not None else 0,
    )
    return cids_f, kids_f, signer_map, corrupt, rev_key


def _extract_capsule_and_key_ids(rec: BiTemporalRecord) -> tuple[list[str], list[str], bool]:
    payload = rec.payload
    cap_ids: list[str] = []
    key_ids: list[str] = []
    has_capsule_meta = False
    if rec.record_id:
        cap_ids.append(rec.record_id)
    for k in ("capsule_id", "source_capsule_id", "proof_capsule_id"):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            cap_ids.append(v.strip())
            has_capsule_meta = True
    for k in ("parent_capsule_ids", "capsule_ids"):
        v = payload.get(k)
        if isinstance(v, (list, tuple)):
            for item in v:
                if item and str(item).strip():
                    cap_ids.append(str(item).strip())
                    has_capsule_meta = True
    for k in ("key_id", "signing_key_id"):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            key_ids.append(v.strip())
            has_capsule_meta = True
    for nested_key in ("signature", "proof_certificate"):
        nested = payload.get(nested_key)
        if isinstance(nested, Mapping):
            has_capsule_meta = True
            kid = nested.get("key_id")
            if isinstance(kid, str) and kid.strip():
                key_ids.append(kid.strip())
    cap_obj = payload.get("capsule")
    if isinstance(cap_obj, Mapping):
        has_capsule_meta = True
        cid = cap_obj.get("capsule_id")
        if isinstance(cid, str) and cid.strip():
            cap_ids.append(cid.strip())
        sig = cap_obj.get("signature")
        if isinstance(sig, Mapping) and sig.get("key_id"):
            key_ids.append(str(sig["key_id"]).strip())
    return cap_ids, key_ids, has_capsule_meta


def _is_record_revoked(
    rec: BiTemporalRecord,
    revoked_capsule_ids: frozenset[str],
    revoked_key_ids: frozenset[str],
    *,
    signer_map: Mapping[str, str] | None = None,
    revoked_record_ids: frozenset[str] = frozenset(),
    capsule_ledger: Any = None,
    revocation_store_corrupt: bool = False,
) -> bool:
    payload = rec.payload
    if rec.record_id in revoked_record_ids or payload.get("revoked") is True:
        return True
    for status_key in ("status", "state", "capsule_status"):
        val = payload.get(status_key)
        if val is not None and str(val).strip().lower() == "revoked":
            return True
    cap_ids, key_ids, has_meta = _extract_capsule_and_key_ids(rec)
    if signer_map:
        for cid in cap_ids:
            mapped_kid = signer_map.get(cid)
            if mapped_kid:
                key_ids.append(mapped_kid)
    if revocation_store_corrupt and has_meta:
        return True
    if revoked_capsule_ids and any(cid in revoked_capsule_ids for cid in cap_ids):
        return True
    if revoked_key_ids and any(kid in revoked_key_ids for kid in key_ids):
        return True
    is_revoked_fn = getattr(capsule_ledger, "is_revoked", None)
    if callable(is_revoked_fn):
        for cid in cap_ids:
            try:
                if bool(is_revoked_fn(cid)):
                    return True
            except Exception:
                return True
    return False


# ---------------------------------------------------------------------------
# Verified Native Blood Memory PPR Routing (circuit-breaker + fallback)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _PprCandidate:
    record_id: str
    score: float
    hop_distance: int


def _try_native_memory_ppr(
    root: Path,
    ops_dir: Path,
    profile: _ConeProfile,
    *,
    as_of: str | float | int | None,
    as_of_given: bool,
    eval_ts: float,
    hops: int,
    recall_k: int,
    max_chars: int,
    timeout_s: float,
    record_ledger: bool,
    ledger_path: Path,
    native_dispatcher: Any = None,
) -> tuple[list[_PprCandidate] | None, bool, str, str | None, str | None]:
    """Query verified ``fractalpus-native memory query`` with fail-closed fallback."""
    import os
    import subprocess

    if os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower() in _NATIVE_OPT_OUT_TRUTHY:
        return None, False, "python_fallback", "env_opt_out", None

    try:
        from fractalpus.native_cutover.circuit_breaker import CircuitState
        from fractalpus.native_cutover.dispatcher import (
            NativeHotPathDispatcher,
            emit_native_dispatch_ledger,
        )
        from fractalpus.native_cutover.manifest import UNIFIED_BINARY_TARGET
        from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
    except Exception:
        return None, False, "python_fallback", "native_dispatcher_unavailable", None

    t0 = time.perf_counter()
    dispatcher = native_dispatcher or NativeHotPathDispatcher(root, timeout_s=timeout_s)
    sha = ""

    def _fallback(
        reason: str,
        *,
        trip: bool = False,
        record_failure: bool = False,
        sha_hex: str = "",
    ) -> tuple[None, bool, str, str, str | None]:
        elapsed = (time.perf_counter() - t0) * 1000.0
        try:
            if trip:
                dispatcher.breaker.trip_open("memory", reason)
            elif record_failure:
                dispatcher.breaker.record_failure("memory", reason)
        except Exception:
            pass
        if record_ledger:
            try:
                emit_native_dispatch_ledger(
                    ledger_path,
                    domain="memory",
                    phase="cone_injector",
                    used_native=False,
                    elapsed_ms=elapsed,
                    binary_sha256=sha_hex,
                    fallback_reason=reason,
                )
            except Exception:
                pass
        return None, False, "python_fallback", reason, (sha_hex or None)

    probe_acquired = False
    probe_completed = False
    try:
        try:
            if not dispatcher.breaker.allow_native("memory"):
                st = dispatcher.breaker.get_state("memory")
                probe_completed = True
                return _fallback(f"circuit_breaker_{st.state.value.lower()}")
            probe_acquired = dispatcher.breaker.get_state("memory").state == CircuitState.HALF_OPEN
            exe, vr, _src = dispatcher.resolve_verified_unified_binary()
        except Exception as exc:
            probe_completed = True
            return _fallback(f"resolver_error:{type(exc).__name__}", record_failure=probe_acquired)

        if exe is None or not vr.verified:
            probe_completed = True
            return _fallback(
                f"tampered:{vr.reason}" if vr.tampered else f"binary_unavailable:{vr.reason}",
                trip=bool(vr.tampered),
                record_failure=probe_acquired,
                sha_hex=vr.actual_sha256 or "",
            )
        sha = (vr.actual_sha256 or "").strip().lower()
        try:
            v_ok, v_reason, v_trip, _ = dispatcher._validate_verdict_report(
                domain="memory",
                resolved_target=UNIFIED_BINARY_TARGET,
                actual_sha256=sha,
                require_verdict=True,
            )
        except Exception as exc:
            probe_completed = True
            return _fallback(f"verdict_check_error:{type(exc).__name__}", record_failure=probe_acquired, sha_hex=sha)
        if not v_ok:
            probe_completed = True
            return _fallback(v_reason, trip=v_trip, record_failure=probe_acquired, sha_hex=sha)

        budget_chars = max(1, min(_NATIVE_MAX_BUDGET_CHARS, int(max_chars) if max_chars > 0 else 1))
        sub_argv: list[str] = [
            "query", "--json", "--hops", str(hops), "--top-k", str(recall_k),
            "--budget-chars", str(budget_chars),
        ]
        pyramid_path = (ops_dir / "research" / "prior_art_pyramid.jsonl").resolve()
        graveyard_path = (ops_dir / "graveyard.jsonl").resolve()
        causal_path = (ops_dir / "causal_graveyard.json").resolve()
        if pyramid_path.is_file():
            sub_argv.extend(["--pyramid", str(pyramid_path)])
        if graveyard_path.is_file():
            sub_argv.extend(["--graveyard", str(graveyard_path)])
        if causal_path.is_file():
            sub_argv.extend(["--causal-graveyard", str(causal_path)])
        if profile.globs:
            sub_argv.extend(["--globs", ",".join(profile.globs)])
        if as_of_given and as_of is not None:
            sub_argv.extend(["--as-of", str(as_of)])
        # Omit --now-ts: native maps kind="claim" to capsule_kind="pheromone" with
        # default created_at=0/ttl=3600, which falsely expires non-pheromone claims.
        # Python enforces _is_valid_at_time + valid_to/expires_utc + revocation below.
        sub_argv.append(profile.query_text)

        try:
            argv = dispatcher._build_argv_for_domain(exe, "memory", sub_argv)
            proc = subprocess.run(
                argv,
                capture_output=True,
                timeout=timeout_s,
                check=False,
                cwd=str(root),
                **windows_silent_subprocess_kwargs(),
            )
        except subprocess.TimeoutExpired:
            probe_completed = True
            return _fallback("native_timeout", record_failure=True, sha_hex=sha)
        except OSError as exc:
            probe_completed = True
            return _fallback(f"native_os_error:{type(exc).__name__}", record_failure=True, sha_hex=sha)
        if proc.returncode != 0:
            probe_completed = True
            return _fallback(f"native_nonzero_exit:{proc.returncode}", record_failure=True, sha_hex=sha)

        try:
            payload = json.loads(proc.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            probe_completed = True
            return _fallback("native_invalid_json", record_failure=True, sha_hex=sha)
        if not isinstance(payload, Mapping) or payload.get("ok") is not True:
            probe_completed = True
            return _fallback("native_error_payload", record_failure=True, sha_hex=sha)
        raw_results = payload.get("results")
        if not isinstance(raw_results, list):
            probe_completed = True
            return _fallback("native_missing_results", record_failure=True, sha_hex=sha)

        candidates: list[_PprCandidate] = []
        for item in raw_results:
            if not isinstance(item, Mapping):
                probe_completed = True
                return _fallback("native_malformed_result", record_failure=True, sha_hex=sha)
            rid = str(item.get("record_id") or "").strip()
            raw_score = item.get("score", 0.0)
            raw_hop = item.get("hop_distance", 1)
            if not rid or isinstance(raw_score, bool) or isinstance(raw_hop, bool) or not isinstance(raw_hop, int) or raw_hop < 0:
                probe_completed = True
                return _fallback("native_malformed_result", record_failure=True, sha_hex=sha)
            try:
                score = float(raw_score)
            except (TypeError, ValueError, OverflowError):
                probe_completed = True
                return _fallback("native_malformed_result", record_failure=True, sha_hex=sha)
            if not math.isfinite(score):
                probe_completed = True
                return _fallback("native_malformed_result", record_failure=True, sha_hex=sha)
            candidates.append(_PprCandidate(record_id=rid, score=score, hop_distance=raw_hop))

        elapsed = (time.perf_counter() - t0) * 1000.0
        probe_completed = True
        try:
            dispatcher.breaker.record_success("memory")
        except Exception:
            pass
        if record_ledger:
            try:
                emit_native_dispatch_ledger(
                    ledger_path,
                    domain="memory",
                    phase="cone_injector",
                    used_native=True,
                    elapsed_ms=elapsed,
                    binary_sha256=sha,
                )
            except Exception:
                pass
        return candidates, True, "native", None, sha
    finally:
        if probe_acquired and not probe_completed:
            try:
                dispatcher.breaker.record_failure("memory", "probe_aborted")
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Cached Loading of Ops Files
# ---------------------------------------------------------------------------


def _stat_sig(path: Path) -> tuple[str, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_mtime_ns, st.st_size)


def _compute_ops_signature(ops_dir: Path) -> tuple[tuple[str, int, int], ...]:
    sigs: list[tuple[str, int, int]] = []
    for rel in (
        Path("research") / "prior_art_pyramid.jsonl",
        Path("graveyard.jsonl"),
        Path("causal_graveyard.json"),
    ):
        sig = _stat_sig(ops_dir / rel)
        if sig is not None:
            sigs.append(sig)

    ph_dir = ops_dir / "pheromones"
    if ph_dir.is_dir():
        try:
            for child in sorted(ph_dir.glob("*.pheromones.json")):
                sig = _stat_sig(child)
                if sig is not None:
                    sigs.append(sig)
        except OSError:
            pass

    sigs.sort(key=lambda item: item[0])
    return tuple(sigs)


def _load_ops_state_cached(ops_dir: Path) -> tuple[_CachedOpsState, bool]:
    cache_key = str(ops_dir.resolve())
    sig = _compute_ops_signature(ops_dir)

    with _CACHE_LOCK:
        existing = _OPS_CACHE.get(cache_key)
        if existing is not None and existing.signature == sig:
            return existing, True

    graph = BiTemporalHypergraph()
    records_by_id: dict[str, BiTemporalRecord] = {}
    scar_ids: set[str] = set()
    revoked_record_ids: set[str] = set()

    def _ingest_dict(raw: Mapping[str, Any], *, force_scar: bool = False) -> None:
        raw_rid = str(raw.get("record_id") or raw.get("id") or "").strip()
        is_revoked_tombstone = raw.get("revoked") is True or any(
            str(raw.get(k) or "").strip().lower() == "revoked"
            for k in ("status", "state", "capsule_status")
        )
        if is_revoked_tombstone:
            if raw_rid:
                revoked_record_ids.add(raw_rid)
                records_by_id.pop(raw_rid, None)
            return
        if not _is_structurally_eligible(raw):
            return
        try:
            rec = normalize_bitemporal_record(raw)
        except (TypeError, ValueError):
            return
        if rec.record_id in revoked_record_ids:
            return
        graph.add_record(rec)
        records_by_id[rec.record_id] = rec
        if force_scar or rec.kind.lower() in _SCAR_KINDS:
            scar_ids.add(rec.record_id)

    pyramid_path = ops_dir / "research" / "prior_art_pyramid.jsonl"
    if pyramid_path.is_file():
        try:
            with pyramid_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, Mapping):
                        _ingest_dict(obj, force_scar=False)
        except OSError:
            pass

    graveyard_path = ops_dir / "graveyard.jsonl"
    if graveyard_path.is_file():
        try:
            with graveyard_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, Mapping):
                        _ingest_dict(obj, force_scar=True)
        except OSError:
            pass

    causal_path = ops_dir / "causal_graveyard.json"
    if causal_path.is_file():
        try:
            data = json.loads(causal_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            data = None
        if isinstance(data, Mapping):
            scars = data.get("scars")
            if isinstance(scars, list):
                for item in scars:
                    if isinstance(item, Mapping):
                        _ingest_dict(item, force_scar=True)

    json_pheromones: list[PheromoneEntry] = []
    ph_dir = ops_dir / "pheromones"
    if ph_dir.is_dir():
        try:
            for ph_file in sorted(ph_dir.glob("*.pheromones.json")):
                try:
                    raw = json.loads(ph_file.read_text(encoding="utf-8", errors="replace"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(raw, Mapping):
                    continue
                entries = raw.get("entries")
                if not isinstance(entries, list):
                    continue
                for item in entries:
                    if not isinstance(item, Mapping):
                        continue
                    try:
                        json_pheromones.append(PheromoneEntry.from_dict(item))
                    except (KeyError, TypeError, ValueError):
                        continue
        except OSError:
            pass

    new_state = _CachedOpsState(
        signature=sig,
        hypergraph=graph,
        records_by_id=records_by_id,
        scar_ids=frozenset(scar_ids),
        revoked_record_ids=frozenset(revoked_record_ids),
        json_pheromones=tuple(json_pheromones),
        ppr_cache={},
    )
    with _CACHE_LOCK:
        _OPS_CACHE[cache_key] = new_state
    return new_state, False


# ---------------------------------------------------------------------------
# Read-Only SQLite Stigmergic Board Recall
# ---------------------------------------------------------------------------


def _sqlite_db_sig(db_path: Path) -> tuple[int, int, int, int]:
    try:
        st_db = db_path.stat()
        db_m, db_s = st_db.st_mtime_ns, st_db.st_size
    except OSError:
        db_m, db_s = 0, 0
    wal_path = db_path.with_name(db_path.name + "-wal")
    try:
        st_wal = wal_path.stat()
        wal_m, wal_s = st_wal.st_mtime_ns, st_wal.st_size
    except OSError:
        wal_m, wal_s = 0, 0
    return (db_m, db_s, wal_m, wal_s)


def _load_sqlite_rows_cached(db_path: Path) -> tuple[dict[str, Any], ...]:
    """Load sanitized active-candidate rows from ``board.sqlite3`` with WAL-aware caching.

    Always closes the read-only SQLite connection immediately so Windows temp
    directories and concurrent writers are never blocked.
    """
    cache_key = str(db_path.resolve())
    sig = _sqlite_db_sig(db_path)
    with _CACHE_LOCK:
        cached = _SQLITE_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            return cached[1]

    uri = db_path.resolve().as_uri() + "?mode=ro"
    sql = (
        "SELECT pheromone_id, kind, scope, summary, evidence, author_cid, worktree_id, "
        "created_at, ttl_seconds, strength, access_count, superseded_by, tags_json "
        "FROM pheromones WHERE superseded_by IS NULL"
    )
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.05)
        conn.row_factory = sqlite3.Row
        raw_rows = conn.execute(sql).fetchall()
    except sqlite3.Error:
        return ()
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    parsed_rows: list[dict[str, Any]] = []
    for row in raw_rows:
        raw_summary = str(row["summary"] or "").strip()
        if not raw_summary:
            continue
        parsed_rows.append(
            {
                "pheromone_id": str(row["pheromone_id"]),
                "kind": str(row["kind"]),
                "scope": str(row["scope"] or ""),
                "summary": raw_summary,
                "evidence": row["evidence"],
                "author_cid": str(row["author_cid"] or ""),
                "worktree_id": str(row["worktree_id"] or ""),
                "created_at": float(row["created_at"]),
                "ttl_seconds": float(row["ttl_seconds"]),
                "strength": float(row["strength"]),
                "access_count": int(row["access_count"]),
                "superseded_by": row["superseded_by"],
                "tags_json": str(row["tags_json"] or "[]"),
            }
        )

    result = tuple(parsed_rows)
    with _CACHE_LOCK:
        _SQLITE_CACHE[cache_key] = (sig, result)
    return result


def _query_sqlite_pheromones(
    db_path: Path,
    profile: _ConeProfile,
    eval_ts: float,
    *,
    as_of_given: bool,
) -> list[dict[str, Any]]:
    rows = _load_sqlite_rows_cached(db_path)
    hits: list[dict[str, Any]] = []
    for row in rows:
        created_at = row["created_at"]
        ttl_seconds = row["ttl_seconds"]
        if (created_at + ttl_seconds) <= eval_ts:
            continue
        if as_of_given and created_at > eval_ts:
            continue
        raw_scope = row["scope"]
        if profile.globs and not _pheromone_scope_matches_cone(raw_scope, profile):
            continue
        safe_scope = sanitize_public_text(raw_scope)
        if profile.globs and safe_scope != raw_scope and not _pheromone_scope_matches_cone(safe_scope, profile):
            continue
        safe_summary = sanitize_public_text(row["summary"]).strip()
        if not safe_summary:
            continue
        raw_evidence = row["evidence"]
        safe_evidence = sanitize_public_text(str(raw_evidence)) if raw_evidence is not None else None
        try:
            raw_tags = json.loads(row["tags_json"])
        except (TypeError, json.JSONDecodeError):
            raw_tags = []
        safe_tags = tuple(
            sanitize_public_text(str(t)) for t in raw_tags if t is not None and str(t).strip()
        )
        try:
            ph = Pheromone(
                pheromone_id=row["pheromone_id"],
                kind=row["kind"],  # type: ignore[arg-type]
                scope=safe_scope,
                summary=safe_summary,
                evidence=safe_evidence,
                author_cid=sanitize_public_text(row["author_cid"]),
                worktree_id=sanitize_public_text(row["worktree_id"]),
                created_at=created_at,
                ttl_seconds=ttl_seconds,
                strength=row["strength"],
                access_count=row["access_count"],
                superseded_by=row["superseded_by"],
                tags=safe_tags,
            )
        except (TypeError, ValueError):
            continue

        eff = ph.effective_strength(eval_ts)
        if eff <= 0.0:
            continue
        hits.append(
            {
                "pheromone_id": ph.pheromone_id,
                "kind": ph.kind,
                "scope": ph.scope,
                "summary": safe_summary,
                "effective_strength": round(eff, 6),
                "source": "sqlite_board",
                "created_at": ph.created_at,
                "ttl_seconds": ph.ttl_seconds,
            }
        )
    return hits


def _query_json_pheromones(
    entries: tuple[PheromoneEntry, ...],
    profile: _ConeProfile,
    eval_ts: float,
    *,
    as_of_given: bool,
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for entry in entries:
        if as_of_given and eval_ts < entry.deposited_at:
            continue
        if not _json_pheromone_matches_cone(entry, profile):
            continue
        eff = entry.decayed_strength(eval_ts, _DEFAULT_JSON_PHEROMONE_DECAY)
        if eff <= 0.0:
            continue
        safe_scope = sanitize_public_text(entry.key)
        raw_summary = entry.reason.strip() if entry.reason.strip() else entry.key
        safe_summary = sanitize_public_text(raw_summary).strip()
        if not safe_summary:
            continue
        hits.append(
            {
                "pheromone_id": f"json-{entry.kind}-{safe_scope}",
                "kind": entry.kind,
                "scope": safe_scope,
                "summary": safe_summary,
                "effective_strength": round(eff, 6),
                "source": "json_blackboard",
                "created_at": entry.deposited_at,
                "ttl_s": entry.ttl_s,
            }
        )
    return hits


# ---------------------------------------------------------------------------
# Rendering & Truncation
# ---------------------------------------------------------------------------


def _trim_word_boundary(text: str, limit: int) -> str:
    """Trim *text* to at most *limit* characters on a word boundary + ``...``."""
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    if limit <= 3:
        return clean[: max(0, limit)]
    budget = limit - 3
    cut = clean[:budget]
    sp = cut.rfind(" ")
    if sp >= budget // 2:
        cut = cut[:sp]
    return cut.rstrip(" ,;:.-") + "..."


def _render_cone_block(
    *,
    repel_hits: Sequence[dict[str, Any]],
    scar_hits: Sequence[dict[str, Any]],
    ppr_hits: Sequence[dict[str, Any]],
    other_ph_hits: Sequence[dict[str, Any]],
    max_chars: int,
) -> str:
    if max_chars <= 0:
        return ""
    if not (repel_hits or scar_hits or ppr_hits or other_ph_hits):
        return ""

    if max_chars < len(CONE_HEADER):
        return CONE_HEADER[:max_chars]

    candidates: list[str] = []
    for h in repel_hits:
        scope = sanitize_public_text(str(h.get("scope", "")))
        summary = sanitize_public_text(str(h.get("summary", "")))
        candidates.append(f"[repel:{scope}] {summary}")
    for h in scar_hits:
        rid = sanitize_public_text(str(h.get("record_id", "")))
        summary = sanitize_public_text(str(h.get("summary", "")))
        candidates.append(f"[scar:{rid}] {summary}")
    for h in ppr_hits:
        rid = sanitize_public_text(str(h.get("record_id", "")))
        summary = sanitize_public_text(str(h.get("summary", "")))
        candidates.append(f"[ppr:{rid}] {summary}")
    for h in other_ph_hits:
        kind = sanitize_public_text(str(h.get("kind", "attract")))
        scope = sanitize_public_text(str(h.get("scope", "")))
        summary = sanitize_public_text(str(h.get("summary", "")))
        candidates.append(f"[{kind}:{scope}] {summary}")

    lines: list[str] = [CONE_HEADER]
    used = len(CONE_HEADER)
    for line in candidates:
        remaining = max_chars - used - 1  # newline separator
        if remaining <= 4:
            break
        clean_line = " ".join(line.split())
        if len(clean_line) > remaining:
            # Preserve the [tag:id] prefix if possible
            bracket_end = clean_line.find("] ")
            if bracket_end != -1 and remaining > bracket_end + 6:
                prefix = clean_line[: bracket_end + 2]
                body = clean_line[bracket_end + 2 :]
                clean_line = prefix + _trim_word_boundary(body, remaining - len(prefix))
            else:
                clean_line = _trim_word_boundary(clean_line, remaining)
        lines.append(clean_line)
        used += 1 + len(clean_line)

    rendered = sanitize_public_text("\n".join(lines))
    if len(rendered) > max_chars:
        rendered = _trim_word_boundary(rendered, max_chars)
    return rendered


def _try_native_cone_assembly(
    *,
    repo_root: Path,
    scar_hits: Sequence[dict[str, Any]],
    pheromone_hits: Sequence[dict[str, Any]],
    eval_ts: float,
    max_chars: int,
    top_k: int,
    timeout_s: float,
) -> tuple[str | None, bool, str | None, str | None, str | None]:
    """Attempt native Blood S0 cone-block assembly via ``fractalpus.memory.native_cone_bridge``.

    Returns ``(block, used_native, backend, fallback_reason, binary_sha256)``.
    Fail-closed: returns ``(None, False, ...)`` whenever the native binary is
    unavailable, errors, or produces empty/invalid output so callers fall back
    to ``_render_cone_block``.
    """
    if max_chars <= 0 or not (scar_hits or pheromone_hits):
        return None, False, None, None, None
    try:
        from fractalpus.memory.native_cone_bridge import (
            assemble_memory_cone,
            resolve_memory_cone_native_bin,
        )
    except (ImportError, OSError, ValueError, TypeError) as exc:
        return None, False, None, f"bridge_import_error:{type(exc).__name__}", None

    native_bin = resolve_memory_cone_native_bin(repo_root=repo_root)
    if native_bin is None:
        return None, False, None, None, None

    bridge_scars = [
        {
            "record_id": str(h.get("record_id", "")),
            "summary": str(h.get("summary", "")),
            "score": float(h.get("score", 0.0)),
            "trust_tier": ScarTrustTier.RECEIPT_VERIFIED.value,
            "active": True,
        }
        for h in scar_hits
    ]
    bridge_pheromones = [
        {
            "key": str(h.get("pheromone_id") or h.get("scope") or ""),
            "scope": str(h.get("scope", "")),
            "kind": str(h.get("kind", "attract")),
            "summary": str(h.get("summary", "")),
            "strength": float(h.get("effective_strength", 0.0)),
            "deposited_at": float(eval_ts),
        }
        for h in pheromone_hits
    ]

    try:
        res = assemble_memory_cone(
            owned_globs=(),
            scars=bridge_scars,
            pheromones=bridge_pheromones,
            now_ts=eval_ts,
            decay_rate=0.0,
            max_chars=max_chars,
            top_k=max(1, int(top_k)),
            repo_root=repo_root,
            native_bin=native_bin,
            timeout_s=timeout_s,
            prefer_native=True,
        )
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        return None, False, None, f"bridge_error:{type(exc).__name__}", None

    if res.get("used_native") is True and isinstance(res.get("block"), str) and res["block"].strip():
        rendered = sanitize_public_text(res["block"])
        if len(rendered) > max_chars:
            rendered = _trim_word_boundary(rendered, max_chars)
        return (
            rendered,
            True,
            str(res.get("backend") or "native_blood_s0"),
            None,
            res.get("binary_sha256"),
        )
    return (
        None,
        False,
        None,
        str(res.get("fallback_reason")) if res.get("fallback_reason") is not None else None,
        res.get("binary_sha256"),
    )


# ---------------------------------------------------------------------------
# Capability Ledger Recording
# ---------------------------------------------------------------------------


# Cached validation constants from fractalpus.smartscripts.recorder
try:
    from fractalpus.smartscripts.recorder import (
        CAPABILITY_LEDGER_STATES as _LEDGER_STATES,
        VALID_PROVENANCES as _VALID_PROVENANCES,
    )
except Exception:
    _LEDGER_STATES = frozenset(
        {
            "available",
            "enabled",
            "discovered",
            "selected",
            "invoked",
            "executed",
            "effective",
            "verified",
        }
    )
    _VALID_PROVENANCES = frozenset({"live_execution", "synthetic_test"})

_KNOWN_LEDGER_PARENTS: set[str] = set()


def build_cone_ledger_records(
    *,
    glob_count: int,
    ppr_count: int,
    pheromone_count: int,
    scar_count: int,
    block_chars: int,
    elapsed_ms: float,
    effective: bool,
    provenance: str = "live_execution",
    execution_id: str = "",
) -> list[dict[str, Any]]:
    """Build canonical capability ledger records (strict string provenance)."""
    if "invoked" not in _LEDGER_STATES or (effective and "effective" not in _LEDGER_STATES):
        raise ValueError("Required capability ledger states missing from recorder contract")
    if provenance not in _VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; "
            f"expected one of {sorted(_VALID_PROVENANCES)}"
        )

    total_hits = ppr_count + pheromone_count + scar_count
    invoked_detail = {
        "glob_count": glob_count,
        "hit_count": total_hits,
        "elapsed_ms": round(elapsed_ms, 3),
    }
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    invoked_id = uuid.uuid4().hex
    records: list[dict[str, Any]] = [
        {
            "schema_version": "1.0",
            "timestamp_utc": now_iso,
            "event_id": invoked_id,
            "execution_id": str(execution_id),
            "parent_event_id": None,
            "capability_id": CAPABILITY_ID,
            "organ": CAPABILITY_ID,
            "organ_id": CAPABILITY_ID,
            "kind": "memory_organ",
            "stage": "invoked",
            "state": "invoked",
            "provenance": provenance,
            "detail": invoked_detail,
        }
    ]
    if effective:
        records.append(
            {
                "schema_version": "1.0",
                "timestamp_utc": now_iso,
                "event_id": uuid.uuid4().hex,
                "execution_id": str(execution_id),
                "parent_event_id": invoked_id,
                "capability_id": CAPABILITY_ID,
                "organ": CAPABILITY_ID,
                "organ_id": CAPABILITY_ID,
                "kind": "memory_organ",
                "stage": "effective",
                "state": "effective",
                "provenance": provenance,
                "detail": {
                    "chars": block_chars,
                    "ppr_hits": ppr_count,
                    "pheromone_hits": pheromone_count,
                    "scar_hits": scar_count,
                    "elapsed_ms": round(elapsed_ms, 3),
                },
            }
        )
    return records


def _emit_ledger_receipt(
    ledger_path: Path,
    *,
    glob_count: int,
    ppr_count: int,
    pheromone_count: int,
    scar_count: int,
    block_chars: int,
    elapsed_ms: float,
    effective: bool,
    provenance: str,
) -> bool:
    records = build_cone_ledger_records(
        glob_count=glob_count,
        ppr_count=ppr_count,
        pheromone_count=pheromone_count,
        scar_count=scar_count,
        block_chars=block_chars,
        elapsed_ms=elapsed_ms,
        effective=effective,
        provenance=provenance,
    )

    joined_bytes = (
        "\n".join(json.dumps(rec, sort_keys=True, ensure_ascii=False, default=str) for rec in records)
        + "\n"
    ).encode("utf-8")

    try:
        parent = ledger_path.parent
        parent_key = str(parent)
        if parent_key not in _KNOWN_LEDGER_PARENTS:
            if not parent.exists():
                parent.mkdir(parents=True, exist_ok=True)
            _KNOWN_LEDGER_PARENTS.add(parent_key)
        try:
            with open(ledger_path, "ab") as fh:
                fh.write(joined_bytes)
                fh.flush()
        except FileNotFoundError:
            parent.mkdir(parents=True, exist_ok=True)
            with open(ledger_path, "ab") as fh:
                fh.write(joined_bytes)
                fh.flush()
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Public Entrypoint
# ---------------------------------------------------------------------------


def _scar_display_summary(rec: BiTemporalRecord) -> str:
    advice = rec.payload.get("antibody_advice") or rec.payload.get("do_instead")
    if isinstance(advice, str) and advice.strip():
        return advice.strip()
    return rec.summary


def _extract_noul_probability(raw_answer: Any) -> float | None:
    """Parse a finite ``noul`` probability clamped to ``[0.0, 1.0]``."""
    val: Any = raw_answer
    if isinstance(raw_answer, Mapping):
        val = None
        for key in ("probability", "prob", "yes_probability", "score", "p"):
            if key in raw_answer and raw_answer[key] is not None:
                val = raw_answer[key]
                break
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    prob = float(val)
    if not math.isfinite(prob):
        return None
    if prob < 0.0:
        return 0.0
    if prob > 1.0:
        return 1.0
    return prob


def rerank_scars_with_jev(
    query_text: str,
    scar_candidates: Sequence[Mapping[str, Any]],
    *,
    owned_globs: Sequence[str] = (),
    model: str | None = None,
    jev_fn: Any = None,
    timeout_s: float = 2.0,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Optionally rerank scar candidates via S1 ``jev-1.16.0`` (strictly fail-open).

    Returns ``(ranked_scars, jev_used, fallback_reason)``.
    """
    baseline = sorted(
        (dict(item) for item in scar_candidates),
        key=lambda h: (-float(h.get("score", 0.0)), str(h.get("record_id", ""))),
    )
    if not baseline:
        return ([], False, None)

    effective_model = model or MODEL_SLUG_JEV_1_16_0
    safe_query = sanitize_public_text(str(query_text or ""))[:1024]
    safe_globs = [sanitize_public_text(str(g)) for g in owned_globs]

    candidate_entries: list[dict[str, str]] = []
    questions: list[dict[str, str]] = []
    qid_to_idx: dict[str, int] = {}
    rid_to_idx: dict[str, int] = {}
    for idx, cand in enumerate(baseline):
        rid = sanitize_public_text(str(cand.get("record_id") or f"scar_{idx}"))
        summary = sanitize_public_text(str(cand.get("summary") or ""))[:512]
        qid = f"scar_{idx}"
        qid_to_idx[qid] = idx
        rid_to_idx[rid] = idx
        candidate_entries.append({"id": rid, "summary": summary})
        questions.append(
            {
                "id": qid,
                "type": "noul",
                "instructions": (
                    f"Is scar '{rid}' materially relevant to task query '{safe_query}' "
                    f"and owned globs {safe_globs}? Summary: {summary}"
                ),
            }
        )

    state: dict[str, Any] = {
        "task": "memory_cone_scar_rerank",
        "owned_globs": safe_globs,
        "query": safe_query,
        "candidates": candidate_entries,
    }

    try:
        if jev_fn is None:
            if not (
                os.environ.get("JEV_API_KEY", "").strip()
                or os.environ.get("SYSTEMONE_API_KEY", "").strip()
            ):
                return (baseline, False, "missing_api_key")
            from fractalpus import jev_adapter

            ask_pack = jev_adapter.ask_pack
            try:
                raw = ask_pack(
                    state,
                    questions,
                    model=effective_model,
                    caller_scope="fractalpus.memory_cone_injector.scar_rerank",
                    timeout_s=timeout_s,
                )
            except TypeError:
                raw = ask_pack(
                    state,
                    questions,
                    model=effective_model,
                    caller_scope="fractalpus.memory_cone_injector.scar_rerank",
                )
        else:
            raw = jev_fn(state, questions)

        raw_status = getattr(raw, "status", None)
        if raw_status is None and isinstance(raw, Mapping) and "status" in raw:
            raw_status = raw.get("status")
        if raw_status is not None and raw_status != "ok":
            fb = getattr(raw, "fallback_reason", None)
            if fb is None and isinstance(raw, Mapping):
                fb = raw.get("fallback_reason")
            return (baseline, False, str(fb or "jev_unavailable"))

        if isinstance(raw, Mapping):
            answers = raw["answers"] if "answers" in raw else raw
        else:
            answers = getattr(raw, "answers", None)

        if not isinstance(answers, Mapping):
            return (baseline, False, "invalid_jev_response")

        scores_by_idx: dict[int, float] = {}
        for qid, idx in qid_to_idx.items():
            if qid in answers:
                prob = _extract_noul_probability(answers[qid])
                if prob is not None:
                    scores_by_idx[idx] = prob
        if not scores_by_idx:
            for rid, idx in rid_to_idx.items():
                if rid in answers:
                    prob = _extract_noul_probability(answers[rid])
                    if prob is not None:
                        scores_by_idx[idx] = prob

        if not scores_by_idx:
            return (baseline, False, "invalid_jev_response")

        enriched: list[tuple[float, float, str, dict[str, Any]]] = []
        for idx, cand in enumerate(baseline):
            item = dict(cand)
            base_score = float(item.get("score", 0.0))
            rid = str(item.get("record_id", ""))
            if idx in scores_by_idx:
                jscore = round(scores_by_idx[idx], 4)
                item["jev_score"] = jscore
                sort_j = jscore
            else:
                sort_j = -1.0
            enriched.append((sort_j, base_score, rid, item))

        enriched.sort(key=lambda tup: (-tup[0], -tup[1], tup[2]))
        return ([tup[3] for tup in enriched], True, None)
    except Exception as exc:
        return (baseline, False, type(exc).__name__)


def inject_cone_memory(
    repo_root: str | Path,
    *,
    owned_globs: Sequence[str] | str | None = None,
    conversation_id: str | None = None,
    shift_card_path: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    pcp_context: str = "",
    task_context: str = "",
    max_chars: int | None = None,
    as_of: str | float | int | None = None,
    hops: int = 2,
    top_k: int = 5,
    ops_dir: str | Path | None = None,
    board_dir: str | Path | None = None,
    record_ledger: bool = True,
    ledger_path: str | Path | None = None,
    provenance: str = "live_execution",
    trust_policy: Any = None,
    capsule_ledger: Any = None,
    revoked_capsule_ids: Sequence[str] | frozenset[str] | None = None,
    revoked_key_ids: Sequence[str] | frozenset[str] | None = None,
    use_native: bool = True,
    native_timeout_s: float = 0.25,
    native_dispatcher: Any = None,
    enable_jev_rerank: bool = False,
    include_cross_cone_scars: bool = False,
    jev_fn: Any = None,
    jev_timeout_s: float = 2.0,
    tier: str = "full",
    contract_hash: str | None = None,
    seen_digests: Any = None,
    last_digest_sha256: str | None = None,
) -> ConeInjectionResult:
    """Query cone-scoped bi-temporal PPR claims, active scars, and pheromones."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    resolved_ops = (Path(ops_dir) if ops_dir is not None else root / ".ops").resolve()
    effective_max_chars = (
        resolve_cone_injection_max_chars(root, ops_dir=resolved_ops)
        if max_chars is None
        else max(0, int(max_chars))
    )
    target_ledger = (
        Path(ledger_path) if ledger_path is not None else resolved_ops / "capability_ledger.jsonl"
    )

    norm_globs = extract_owned_globs(
        root,
        owned_globs=owned_globs,
        conversation_id=conversation_id,
        shift_card_path=shift_card_path,
        shifts_dir=shifts_dir,
        pcp_context=pcp_context,
    )

    if not norm_globs and not str(task_context or "").strip():
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ledger_ok = False
        if record_ledger:
            ledger_ok = _emit_ledger_receipt(
                target_ledger,
                glob_count=0,
                ppr_count=0,
                pheromone_count=0,
                scar_count=0,
                block_chars=0,
                elapsed_ms=elapsed_ms,
                effective=False,
                provenance=provenance,
            )
        return ConeInjectionResult(
            block="",
            owned_globs=(),
            ppr_hits=(),
            pheromone_hits=(),
            scar_hits=(),
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            cache_hit=False,
            ledger_recorded=ledger_ok,
            effective=False,
            max_chars_effective=effective_max_chars,
        )

    as_of_given = as_of is not None
    if as_of_given:
        parsed_as_of = _parse_timestamp(as_of)
        if parsed_as_of is None:
            raise ValueError(f"Invalid as_of timestamp: {as_of!r}")
        eval_ts = parsed_as_of
    else:
        eval_ts = time.time()

    profile = _build_cone_profile(norm_globs, str(task_context or ""))
    cached_state, cache_hit = _load_ops_state_cached(resolved_ops)
    rev_cids, rev_kids, signer_map, rev_corrupt, rev_key = _merge_revocation_state(
        resolved_ops,
        trust_policy=trust_policy,
        capsule_ledger=capsule_ledger,
        revoked_capsule_ids=revoked_capsule_ids,
        revoked_key_ids=revoked_key_ids,
    )

    # 1. Bi-temporal PPR recall: verified fractalpus-native memory -> Python fallback
    ppr_hits: list[dict[str, Any]] = []
    scar_hits: list[dict[str, Any]] = []
    revoked_dropped = 0
    engine = "python_fallback"
    native_used = False
    fallback_reason: str | None = None
    binary_sha256: str | None = None

    if top_k > 0 and profile.query_text.strip() and (cached_state.records_by_id or cached_state.revoked_record_ids):
        import os as _os

        recall_k = max(top_k * 3, 15)
        norm_hops = max(1, int(hops))
        env_opted_out = _os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower() in _NATIVE_OPT_OUT_TRUTHY
        eff_use_native = bool(use_native) and not env_opted_out
        # Include verdict & breaker stat sigs so warm fallback stays <1ms while
        # promoting a verdict, updating the breaker, or toggling env opt-out
        # invalidates the cache immediately.
        verdict_sig = _stat_sig(root / ".ops" / "native_cutover_verdict.json")
        breaker_sig = _stat_sig(root / ".ops" / "native_circuit_breaker.json")
        ppr_key = (
            profile.query_text,
            str(as_of) if as_of_given else None,
            norm_hops,
            recall_k,
            eff_use_native,
            rev_key,
            verdict_sig,
            breaker_sig,
        )
        cached_entry = None
        if native_dispatcher is None:
            with _CACHE_LOCK:
                cached_entry = cached_state.ppr_cache.get(ppr_key)
        # Revalidate routing eligibility on cached native entries (breaker state).
        if cached_entry is not None and cached_entry[2]:
            try:
                from fractalpus.native_cutover.circuit_breaker import NativeCircuitBreaker

                if not NativeCircuitBreaker(root / ".ops" / "native_circuit_breaker.json").allow_native("memory"):
                    cached_entry = None
            except Exception:
                cached_entry = None
        if cached_entry is not None:
            raw_candidates, engine, native_used, fallback_reason, binary_sha256 = cached_entry
        else:
            raw_candidates = None
            if use_native:
                native_cands, native_used, engine, fallback_reason, binary_sha256 = _try_native_memory_ppr(
                    root,
                    resolved_ops,
                    profile,
                    as_of=as_of,
                    as_of_given=as_of_given,
                    eval_ts=eval_ts,
                    hops=norm_hops,
                    recall_k=recall_k,
                    max_chars=effective_max_chars,
                    timeout_s=native_timeout_s,
                    record_ledger=record_ledger,
                    ledger_path=target_ledger,
                    native_dispatcher=native_dispatcher,
                )
                if native_used and native_cands is not None:
                    raw_candidates = native_cands
            if raw_candidates is None:
                py_results = cached_state.hypergraph.ppr_recall(
                    profile.query_text,
                    as_of=as_of,
                    hops=norm_hops,
                    top_k=recall_k,
                )
                raw_candidates = [
                    _PprCandidate(
                        record_id=it.record.record_id,
                        score=float(it.score),
                        hop_distance=int(it.hop_distance),
                    )
                    for it in py_results
                ]
            if native_dispatcher is None:
                with _CACHE_LOCK:
                    cached_state.ppr_cache[ppr_key] = (
                        raw_candidates,
                        engine,
                        native_used,
                        fallback_reason,
                        binary_sha256,
                    )

        for cand in raw_candidates:
            if cand.record_id in cached_state.revoked_record_ids:
                revoked_dropped += 1
                continue
            rec = cached_state.records_by_id.get(cand.record_id)
            if rec is None:
                continue
            if _is_record_revoked(
                rec,
                rev_cids,
                rev_kids,
                signer_map=signer_map,
                revoked_record_ids=cached_state.revoked_record_ids,
                capsule_ledger=capsule_ledger,
                revocation_store_corrupt=rev_corrupt,
            ):
                revoked_dropped += 1
                continue
            if not _is_valid_at_time(rec, eval_ts, as_of_given=as_of_given):
                continue
            if not _record_matches_cone(rec, profile):
                continue
            if _is_scar_record(rec, cached_state.scar_ids):
                if len(scar_hits) < top_k:
                    scar_hits.append(
                        {
                            "record_id": rec.record_id,
                            "kind": rec.kind,
                            "summary": sanitize_public_text(_scar_display_summary(rec)),
                            "score": round(float(cand.score), 6),
                            "hop_distance": int(cand.hop_distance),
                            "t_valid": rec.t_valid,
                            "t_invalid": rec.t_invalid,
                        }
                    )
            else:
                if len(ppr_hits) < top_k:
                    ppr_hits.append(
                        {
                            "record_id": rec.record_id,
                            "kind": rec.kind,
                            "summary": sanitize_public_text(rec.summary),
                            "score": round(float(cand.score), 6),
                            "hop_distance": int(cand.hop_distance),
                            "t_valid": rec.t_valid,
                            "t_invalid": rec.t_invalid,
                        }
                    )
            if len(ppr_hits) >= top_k and len(scar_hits) >= top_k:
                break

    # 1b. Optional S1 jev-1.16.0 scar relevance ranking (fail-open, opt-in)
    jev_rerank_used = False
    jev_fallback_reason: str | None = None
    if (enable_jev_rerank or jev_fn is not None) and top_k > 0:
        in_cone_scar_ids = {str(h.get("record_id", "")) for h in scar_hits}
        candidates_for_rerank: list[dict[str, Any]] = [
            {**h, "source_cone": "in_cone"} for h in scar_hits
        ]
        if include_cross_cone_scars and cached_state.records_by_id:
            for rid, rec in sorted(cached_state.records_by_id.items()):
                if rid in in_cone_scar_ids:
                    continue
                if not _is_scar_record(rec, cached_state.scar_ids):
                    continue
                if rid in cached_state.revoked_record_ids:
                    revoked_dropped += 1
                    continue
                if _is_record_revoked(
                    rec,
                    rev_cids,
                    rev_kids,
                    signer_map=signer_map,
                    revoked_record_ids=cached_state.revoked_record_ids,
                    capsule_ledger=capsule_ledger,
                    revocation_store_corrupt=rev_corrupt,
                ):
                    revoked_dropped += 1
                    continue
                if not _is_valid_at_time(rec, eval_ts, as_of_given=as_of_given):
                    continue
                candidates_for_rerank.append(
                    {
                        "record_id": rec.record_id,
                        "kind": rec.kind,
                        "summary": sanitize_public_text(_scar_display_summary(rec)),
                        "score": 0.0,
                        "hop_distance": -1,
                        "t_valid": rec.t_valid,
                        "t_invalid": rec.t_invalid,
                        "source_cone": "cross_cone",
                    }
                )
        if candidates_for_rerank:
            ranked_scars, jev_rerank_used, jev_fallback_reason = rerank_scars_with_jev(
                profile.query_text,
                candidates_for_rerank,
                owned_globs=norm_globs,
                jev_fn=jev_fn,
                timeout_s=jev_timeout_s,
            )
            if jev_rerank_used or not include_cross_cone_scars:
                scar_hits = ranked_scars[:top_k]
            else:
                scar_hits = [
                    h for h in ranked_scars if h.get("source_cone") == "in_cone"
                ][:top_k]

    # 2. Pheromones from SQLite WAL board (read-only) + JSON blackboard (cached)
    all_pheromones: list[dict[str, Any]] = []
    db_path = _resolve_board_db_path(root, resolved_ops, board_dir)
    if db_path is not None:
        all_pheromones.extend(
            _query_sqlite_pheromones(db_path, profile, eval_ts, as_of_given=as_of_given)
        )
    if cached_state.json_pheromones:
        all_pheromones.extend(
            _query_json_pheromones(
                cached_state.json_pheromones, profile, eval_ts, as_of_given=as_of_given
            )
        )

    repel_hits = sorted(
        (h for h in all_pheromones if h["kind"] == "repel"),
        key=lambda h: (-float(h["effective_strength"]), str(h["scope"])),
    )
    other_ph_hits = sorted(
        (h for h in all_pheromones if h["kind"] != "repel"),
        key=lambda h: (-float(h["effective_strength"]), str(h["scope"])),
    )
    ordered_pheromones = (repel_hits + other_ph_hits)[: max(0, int(top_k))]
    kept_repels = [h for h in ordered_pheromones if h["kind"] == "repel"]
    kept_others = [h for h in ordered_pheromones if h["kind"] != "repel"]

    # 3. Render compact high-SNR block (native Blood S0 bridge first when eligible, fail-closed Python fallback)
    block = ""
    env_opted_out = (
        os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower()
        in _NATIVE_OPT_OUT_TRUTHY
    )
    if (
        use_native
        and not env_opted_out
        and not ppr_hits
        and (scar_hits or ordered_pheromones)
    ):
        (
            native_block,
            bridge_native_used,
            bridge_engine,
            bridge_fallback_reason,
            bridge_sha,
        ) = _try_native_cone_assembly(
            repo_root=root,
            scar_hits=scar_hits,
            pheromone_hits=ordered_pheromones,
            eval_ts=eval_ts,
            max_chars=effective_max_chars,
            top_k=top_k,
            timeout_s=native_timeout_s,
        )
        if bridge_native_used and native_block:
            block = native_block
            native_used = True
            engine = bridge_engine or "native_blood_s0"
            fallback_reason = None
            binary_sha256 = bridge_sha or binary_sha256
        elif bridge_fallback_reason and fallback_reason is None:
            fallback_reason = bridge_fallback_reason

    if not block:
        block = _render_cone_block(
            repel_hits=kept_repels,
            scar_hits=scar_hits,
            ppr_hits=ppr_hits,
            other_ph_hits=kept_others,
            max_chars=effective_max_chars,
        )

    digest_sha256 = hashlib.sha256(block.encode("utf-8")).hexdigest() if block else ""
    deduped_suppressed = False
    if str(tier).strip().lower() == "tier0":
        from fractalpus.memory.cone_compactor import compact_tier0_cone

        tier0_budget = (
            min(effective_max_chars, TIER0_CONE_MAX_CHARS)
            if max_chars is not None
            else TIER0_CONE_MAX_CHARS
        )
        t0_res = compact_tier0_cone(
            entries=scar_hits,
            block=block,
            owned_globs=norm_globs,
            contract_hash=contract_hash,
            max_chars=tier0_budget,
            seen_digests=seen_digests,
            last_digest_sha256=last_digest_sha256,
        )
        block = t0_res.block
        digest_sha256 = t0_res.digest_sha256
        deduped_suppressed = t0_res.deduped_suppressed

    effective = bool(block)
    query_ms = (time.perf_counter() - t0) * 1000.0

    # 4. Capability ledger receipt
    ledger_ok = False
    if record_ledger:
        target_ledger = (
            Path(ledger_path) if ledger_path is not None else resolved_ops / "capability_ledger.jsonl"
        )
        ledger_ok = _emit_ledger_receipt(
            target_ledger,
            glob_count=len(norm_globs),
            ppr_count=len(ppr_hits),
            pheromone_count=len(ordered_pheromones),
            scar_count=len(scar_hits),
            block_chars=len(block),
            elapsed_ms=query_ms,
            effective=effective,
            provenance=provenance,
        )

    total_ms = (time.perf_counter() - t0) * 1000.0
    return ConeInjectionResult(
        block=block,
        owned_globs=norm_globs,
        ppr_hits=tuple(ppr_hits),
        pheromone_hits=tuple(ordered_pheromones),
        scar_hits=tuple(scar_hits),
        elapsed_ms=total_ms,
        cache_hit=cache_hit,
        ledger_recorded=ledger_ok,
        effective=effective,
        engine=engine,
        native_used=native_used,
        fallback_reason=fallback_reason,
        binary_sha256=binary_sha256,
        revoked_dropped=revoked_dropped,
        max_chars_effective=effective_max_chars,
        jev_rerank_used=jev_rerank_used,
        jev_fallback_reason=jev_fallback_reason,
        digest_sha256=digest_sha256,
        deduped_suppressed=deduped_suppressed,
    )


def inject_tier0_cone(
    repo_root: str | Path,
    *,
    owned_globs: Sequence[str] | str | None = None,
    contract_hash: str | None = None,
    max_chars: int = TIER0_CONE_MAX_CHARS,
    seen_digests: Any = None,
    last_digest_sha256: str | None = None,
    **kwargs: Any,
) -> ConeInjectionResult:
    """Convenience wrapper returning a ``<=600``-char glob-matched Tier-0 cone digest."""
    return inject_cone_memory(
        repo_root,
        owned_globs=owned_globs,
        max_chars=max_chars,
        tier="tier0",
        contract_hash=contract_hash,
        seen_digests=seen_digests,
        last_digest_sha256=last_digest_sha256,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return sorted_vals[lo]
    frac = rank - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus.memory_cone_injector")
    parser.add_argument("--repo", default=".", help="Repository root directory")
    parser.add_argument("--glob", dest="globs", action="append", default=[], help="Owned glob (repeatable)")
    parser.add_argument("--cid", default=None, help="Conversation / shift ID")
    parser.add_argument(
        "--max-chars",
        type=int,
        default=None,
        help="Override cone injection char budget (defaults to config/env)",
    )
    parser.add_argument("--as-of", default=None, help="ISO-8601 timestamp or Unix epoch")
    parser.add_argument(
        "--jev-rerank",
        action="store_true",
        help="Enable optional S1 jev-1.16.0 scar relevance reranking",
    )
    parser.add_argument(
        "--cross-cone-scars",
        action="store_true",
        help="Allow cross-cone scar candidates during Jev reranking",
    )
    parser.add_argument("--benchmark", type=int, default=0, help="Run N iterations and report latency stats")
    parser.add_argument("--no-ledger", action="store_true", help="Disable capability ledger recording")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(list(argv) if argv is not None else None)

    record_ledger = not args.no_ledger
    if args.benchmark and args.benchmark > 0:
        samples: list[float] = []
        last_res: ConeInjectionResult | None = None
        for _ in range(args.benchmark):
            res = inject_cone_memory(
                args.repo,
                owned_globs=args.globs or None,
                conversation_id=args.cid,
                max_chars=args.max_chars,
                as_of=args.as_of,
                record_ledger=record_ledger,
                enable_jev_rerank=args.jev_rerank,
                include_cross_cone_scars=args.cross_cone_scars,
            )
            samples.append(res.elapsed_ms)
            last_res = res
        ordered = sorted(samples)
        median_ms = _percentile(ordered, 50.0)
        p95_ms = _percentile(ordered, 95.0)
        report = {
            "iterations": args.benchmark,
            "min_ms": round(ordered[0], 3),
            "median_ms": round(median_ms, 3),
            "p95_ms": round(p95_ms, 3),
            "max_ms": round(ordered[-1], 3),
            "target_latency_ms": TARGET_LATENCY_MS,
            "passed": p95_ms < TARGET_LATENCY_MS,
            "effective": bool(last_res.effective) if last_res is not None else False,
            "cache_hit_last": bool(last_res.cache_hit) if last_res is not None else False,
        }
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(
                f"iterations={report['iterations']} min={report['min_ms']}ms "
                f"median={report['median_ms']}ms p95={report['p95_ms']}ms "
                f"max={report['max_ms']}ms target={TARGET_LATENCY_MS}ms "
                f"passed={report['passed']}"
            )
        return 0 if report["passed"] else 1

    res = inject_cone_memory(
        args.repo,
        owned_globs=args.globs or None,
        conversation_id=args.cid,
        max_chars=args.max_chars,
        as_of=args.as_of,
        record_ledger=record_ledger,
        enable_jev_rerank=args.jev_rerank,
        include_cross_cone_scars=args.cross_cone_scars,
    )
    if args.json:
        print(json.dumps(res.to_dict(), indent=2, sort_keys=True))
    elif res.block:
        print(res.block)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
