"""Trigger A (R9): Zero-network, fail-open pre-flight organism context consult.

Reads local graveyard scars, healthy SmartScripts capabilities, and local
prior-art artifacts under a strict character budget (<= 900 chars) and wave
cache with index mtime_ns + size invalidation.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Sequence


def _is_finite_number(val: Any) -> bool:
    """Return True iff val is a real int/float (not bool) and finite."""
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token}")

from ._io import atomic_write_json, read_jsonl_safe, sha256_canonical_json


def _emit_rsi_decision_effect(
    *,
    surface: str,
    event: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed
        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    eff_ops: Path | str | None = ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    if not eff_ops:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.rsi.consult"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
        "surface": surface,
        "event": event,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"rsi:{event}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"surface": surface, "event": event, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None

MAX_TOTAL_CHARS = 12000
DEFAULT_CONSULT_MAX_CHARS = 2400
SCARS_CHAR_BUDGET = 1200
SMARTSCRIPTS_CHAR_BUDGET = 800
PRIOR_ART_CHAR_BUDGET = 600
_COORDINATOR_LEVELS = frozenset({"l0", "l1"})
_COORDINATOR_ROLES = frozenset({"coordinator", "chief_of_staff", "cos", "l0", "l1"})
_SCAR_ID_RE = re.compile(r"\bscar-[a-z0-9_.-]+", re.IGNORECASE)
_COORDINATOR_SKIP_SMARTSCRIPT_EXACT = frozenset(
    {
        "rust-check",
        "ts-test",
        "stack-rust-cargo-verify",
        "stack-node-ts-verify",
        "stack-python-pytest-verify",
        "stack-go-test-verify",
        "stack-blood-verify",
        "blood-check",
        "blood-build",
        "blood-test",
    }
)
_COORDINATOR_SKIP_SMARTSCRIPT_PREFIXES = (
    "rust-",
    "cargo-",
    "rustc-",
    "ts-",
    "tsc-",
    "node-",
    "npm-",
    "pnpm-",
    "yarn-",
    "eslint-",
    "vitest-",
    "jest-",
    "go-test",
    "pytest-",
    "ruff-",
    "blood-check",
    "blood-build",
    "blood-test",
    "stack-rust-",
    "stack-node-",
    "stack-python-",
    "stack-go-",
    "stack-blood-",
)


def _is_language_smartscript(sid: str, entry: dict[str, Any] | None = None) -> bool:
    """Return True for language/compiler/test SmartScripts irrelevant to L0/L1 coordinators."""
    sid_low = str(sid or "").strip().lower()
    if sid_low in _COORDINATOR_SKIP_SMARTSCRIPT_EXACT:
        return True
    if sid_low.startswith(_COORDINATOR_SKIP_SMARTSCRIPT_PREFIXES):
        return True
    if isinstance(entry, dict):
        name_low = str(entry.get("name") or entry.get("skill_id") or "").strip().lower()
        if name_low in _COORDINATOR_SKIP_SMARTSCRIPT_EXACT or name_low.startswith(
            _COORDINATOR_SKIP_SMARTSCRIPT_PREFIXES
        ):
            return True
    return False


def _is_coordinator_lane(level: str, role: str) -> bool:
    return (
        str(level or "").strip().lower() in _COORDINATOR_LEVELS
        or str(role or "").strip().lower() in _COORDINATOR_ROLES
    )


def _extract_existing_scar_ids(text: str) -> set[str]:
    if not text:
        return set()
    return {m.lower() for m in _SCAR_ID_RE.findall(text)}
DEFAULT_CACHE_TTL_S = 1800
DEFAULT_BUDGET_MS = 100.0
_MAX_SMARTSCRIPTS_FALLBACK_DIRS = 512
_MAX_GRAVEYARD_FALLBACK_RECORDS = 2048
_GRAVEYARD_FALLBACK_TAIL_BYTES = 65536
_VERSION_MANIFEST_DOT_RE = re.compile(r"^v(\d+)\.manifest\.json$")
_VERSION_DIR_RE = re.compile(r"^v(\d+)$")

_HEADER = "## Pre-Flight Organism Context\n"
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{1,}", re.IGNORECASE)
_SAFE_WAVE_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "only",
        "your",
        "must",
        "will",
        "have",
        "been",
        "are",
        "was",
        "were",
        "not",
        "all",
        "any",
        "can",
        "use",
        "run",
        "set",
        "add",
        "get",
        "new",
        "file",
        "files",
        "path",
        "paths",
        "work",
        "task",
    }
)
_INACTIVE_SCAR_STATES = frozenset(
    {
        "retired",
        "inactive",
        "archived",
        "expired",
        "superseded",
        "closed",
        "deleted",
        "disabled",
    }
)
_UNHEALTHY_SCRIPT_STATES = frozenset(
    {
        "degraded",
        "quarantined",
        "retired",
        "disabled",
        "inactive",
        "broken",
        "failed",
        "unhealthy",
    }
)


def _as_list(val: Sequence[str] | str | None) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val] if val.strip() else []
    return [str(x).strip() for x in val if str(x).strip()]


def _sanitize_wave_id(wave_id: str) -> str:
    cleaned = _SAFE_WAVE_RE.sub("-", wave_id.strip()).strip("-._")
    return cleaned[:64] if cleaned else "default"


def _derive_wave_id(slot: str, owned_globs: list[str], wave_id: str | None) -> str:
    if wave_id and wave_id.strip():
        return _sanitize_wave_id(wave_id)
    digest = sha256_canonical_json(
        {"slot": slot or "", "owned_globs": sorted(owned_globs)}
    )[:12]
    prefix = _sanitize_wave_id(slot) if slot else "wave"
    return f"{prefix[:32]}-{digest}"


def _tokenize(*parts: str) -> set[str]:
    tokens: set[str] = set()
    for part in parts:
        if not part:
            continue
        for match in _TOKEN_RE.findall(part.lower()):
            cleaned = match.strip("._-")
            if len(cleaned) >= 2 and cleaned not in _STOP_WORDS:
                tokens.add(cleaned)
                for sub in re.split(r"[_./-]+", cleaned):
                    if len(sub) >= 3 and sub not in _STOP_WORDS:
                        tokens.add(sub)
    return tokens


def _stat_sig(path: Path) -> dict[str, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return {"mtime_ns": int(st.st_mtime_ns), "size": int(st.st_size)}


def _resolve_skill_manifest_path(
    skill_dir: Path,
    active_data: dict[str, Any] | None = None,
) -> Path | None:
    """Resolve the manifest path for a skill directory deterministically."""
    if isinstance(active_data, dict):
        ver = active_data.get("active_version")
        if ver is not None and not isinstance(ver, bool):
            ver_str = str(ver).strip()
            if (
                ver_str
                and "/" not in ver_str
                and "\\" not in ver_str
                and ".." not in ver_str
            ):
                for candidate in (
                    skill_dir / f"v{ver_str}.manifest.json",
                    skill_dir / f"v{ver_str}" / "manifest.json",
                    skill_dir / "manifest.json",
                ):
                    if candidate.is_file():
                        return candidate
                return None

    direct = skill_dir / "manifest.json"
    if direct.is_file():
        return direct

    try:
        entries = list(skill_dir.iterdir())
    except OSError:
        return None

    dot_candidates: list[tuple[int, Path]] = []
    dir_candidates: list[tuple[int, Path]] = []
    for entry in entries:
        if entry.is_file():
            match = _VERSION_MANIFEST_DOT_RE.match(entry.name)
            if match:
                dot_candidates.append((int(match.group(1)), entry))
        elif entry.is_dir():
            match = _VERSION_DIR_RE.match(entry.name)
            if match:
                mpath = entry / "manifest.json"
                if mpath.is_file():
                    dir_candidates.append((int(match.group(1)), mpath))

    if dot_candidates:
        dot_candidates.sort(key=lambda item: (item[0], item[1].name))
        return dot_candidates[-1][1]
    if dir_candidates:
        dir_candidates.sort(key=lambda item: (item[0], item[1].parent.name))
        return dir_candidates[-1][1]
    return None


def _is_active_scar(entry: dict[str, Any]) -> bool:
    if entry.get("active") is False:
        return False
    if entry.get("receipt_verified") is False:
        return False
    trust_tier = str(entry.get("trust_tier") or "").strip().lower()
    if trust_tier == "unverified_note":
        return False
    if str(entry.get("superseded_by") or "").strip():
        return False
    if str(entry.get("invalid_at") or "").strip():
        return False
    status = str(entry.get("status") or entry.get("state") or "active").strip().lower()
    return status not in _INACTIVE_SCAR_STATES


def _load_graveyard_scars(
    ops_dir: Path,
    *,
    tail_bytes: int = _GRAVEYARD_FALLBACK_TAIL_BYTES,
    max_records: int | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Read `graveyard.jsonl` and deduplicate by `id`/`scar_id` keeping latest state."""
    gy_path = ops_dir / "graveyard.jsonl"
    if not gy_path.is_file():
        return []
    records = read_jsonl_safe(gy_path, tail_bytes=tail_bytes)
    if max_records is not None and max_records > 0:
        records = records[-max_records:]
    dedup: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for idx, rec in enumerate(records):
        rec_id = str(rec.get("id") or rec.get("scar_id") or "").strip()
        key = rec_id if rec_id else f"gy-{idx}"
        if key not in dedup:
            order.append(key)
        dedup[key] = rec
    return [(key, dedup[key]) for key in order]


def _is_unhealthy_script(entry: dict[str, Any]) -> bool:
    health = str(
        entry.get("health")
        or entry.get("health_state")
        or entry.get("status")
        or "healthy"
    ).strip().lower()
    if health in _UNHEALTHY_SCRIPT_STATES:
        return True
    if (
        entry.get("quarantined") is True
        or entry.get("degraded") is True
        or entry.get("enabled") is False
        or entry.get("rollback_disabled") is True
    ):
        return True
    return False


def _load_skill_entry_from_dir(skill_dir: Path) -> dict[str, Any] | None:
    """Build a normalized capability entry from `<skill_dir>`, skipping unhealthy skills."""
    active_raw = _safe_load_json(skill_dir / "active.json")
    active = active_raw if isinstance(active_raw, dict) else None
    manifest_path = _resolve_skill_manifest_path(skill_dir, active)
    manifest_raw = _safe_load_json(manifest_path) if manifest_path is not None else None
    if manifest_path is not None and not isinstance(manifest_raw, dict):
        return None
    manifest = manifest_raw if isinstance(manifest_raw, dict) else None
    if active is None and manifest is None:
        return None

    health_raw = _safe_load_json(skill_dir / "health.json")
    health = health_raw if isinstance(health_raw, dict) else {}

    if (
        (active is not None and _is_unhealthy_script(active))
        or (manifest is not None and _is_unhealthy_script(manifest))
        or _is_unhealthy_script(health)
    ):
        return None

    a = active or {}
    m = manifest or {}

    skill_id = str(
        m.get("skill_id")
        or a.get("skill_id")
        or m.get("id")
        or a.get("id")
        or skill_dir.name
    ).strip() or skill_dir.name

    workflow_name = str(
        m.get("workflow_name")
        or a.get("workflow_name")
        or m.get("title")
        or a.get("title")
        or m.get("name")
        or a.get("name")
        or skill_id
    ).strip() or skill_id

    active_version = a.get("active_version")
    if active_version is None or isinstance(active_version, bool):
        active_version = m.get("version")
        if isinstance(active_version, bool):
            active_version = None

    steps_raw = m.get("steps")
    if not isinstance(steps_raw, list):
        steps_raw = a.get("steps") if isinstance(a.get("steps"), list) else []
    steps = [s for s in steps_raw if isinstance(s, dict)]

    raw_tags = m.get("tags") if isinstance(m.get("tags"), list) else a.get("tags")
    tags = [
        str(t).strip()
        for t in (raw_tags or [])
        if isinstance(t, (str, int, float)) and str(t).strip()
    ]

    script_filename = str(
        m.get("script_filename") or a.get("script_filename") or ""
    ).strip()
    entrypoint = str(
        m.get("command")
        or m.get("entrypoint")
        or a.get("command")
        or a.get("entrypoint")
        or script_filename
        or ""
    ).strip()
    if not entrypoint and steps:
        entrypoint = str(steps[0].get("action") or "").strip()

    health_state = str(
        health.get("health_state")
        or health.get("health")
        or health.get("status")
        or a.get("health_state")
        or a.get("health")
        or a.get("status")
        or m.get("health_state")
        or m.get("health")
        or "healthy"
    ).strip().lower()

    desc = str(
        m.get("description")
        or m.get("summary")
        or m.get("capability")
        or a.get("description")
        or a.get("summary")
        or a.get("capability")
        or workflow_name
        or ""
    ).strip()

    provenance = str(m.get("provenance") or a.get("provenance") or "").strip()

    return {
        "skill_id": skill_id,
        "name": skill_id,
        "workflow_name": workflow_name,
        "description": desc,
        "active_version": active_version,
        "provenance": provenance,
        "step_count": len(steps),
        "steps": steps,
        "tags": tags,
        "script_filename": script_filename,
        "command": entrypoint,
        "entrypoint": entrypoint,
        "health_state": health_state,
        "status": health_state,
        "degraded": False,
        "quarantined": False,
        "enabled": True,
        "rollback_disabled": False,
    }


def _scan_smartscripts_fallback(ops_dir: Path) -> list[tuple[str, dict[str, Any]]]:
    ss_dir = ops_dir / "smartscripts"
    if not ss_dir.is_dir():
        return []
    try:
        subdirs = [p for p in sorted(ss_dir.iterdir(), key=lambda p: p.name) if p.is_dir()]
    except OSError:
        return []
    items: list[tuple[str, dict[str, Any]]] = []
    for sdir in subdirs[:_MAX_SMARTSCRIPTS_FALLBACK_DIRS]:
        entry = _load_skill_entry_from_dir(sdir)
        if entry is not None:
            items.append((str(entry["skill_id"]), entry))
    return items


def _smartscripts_fallback_sig(ops_dir: Path) -> dict[str, Any] | None:
    ss_dir = ops_dir / "smartscripts"
    if not ss_dir.is_dir():
        return None
    dir_sig = _stat_sig(ss_dir)
    try:
        subdirs = [p for p in sorted(ss_dir.iterdir(), key=lambda p: p.name) if p.is_dir()]
    except OSError:
        return {"dir": dir_sig, "skills": {}}
    skills_sig: dict[str, dict[str, Any]] = {}
    for sdir in subdirs[:_MAX_SMARTSCRIPTS_FALLBACK_DIRS]:
        active_path = sdir / "active.json"
        active_sig = _stat_sig(active_path)
        active_data = _safe_load_json(active_path) if active_sig is not None else None
        manifest_path = _resolve_skill_manifest_path(
            sdir, active_data if isinstance(active_data, dict) else None
        )
        manifest_rel = (
            manifest_path.relative_to(sdir).as_posix()
            if manifest_path is not None
            else None
        )
        manifest_sig = _stat_sig(manifest_path) if manifest_path is not None else None
        health_sig = _stat_sig(sdir / "health.json")
        if active_sig is not None or manifest_sig is not None or health_sig is not None:
            skills_sig[sdir.name] = {
                "active": active_sig,
                "manifest": manifest_rel,
                "manifest_sig": manifest_sig,
                "health": health_sig,
            }
    return {"dir": dir_sig, "skills": skills_sig}


def _index_sig(ops_dir: Path) -> dict[str, Any]:
    return {
        "scars": _stat_sig(ops_dir / "graveyard_scars_index.json"),
        "smartscripts": _stat_sig(ops_dir / "smartscripts" / "capability_index.json"),
        "graveyard_jsonl": _stat_sig(ops_dir / "graveyard.jsonl"),
        "smartscripts_fallback": _smartscripts_fallback_sig(ops_dir),
        "causal_memory": _stat_sig(ops_dir / "causal_memory.jsonl"),
        "causal_graveyard": _stat_sig(ops_dir / "causal_graveyard.json"),
        "blackboard_g1": _stat_sig(ops_dir / "blackboard_g1.json"),
        "prior_art_pyramid": _stat_sig(ops_dir / "research" / "prior_art_pyramid.jsonl"),
    }


def _log_degraded_organ(
    organ: str,
    exc: BaseException,
    *,
    context: str = "",
    ops_dir: Path | None = None,
) -> None:
    """Record a degraded optional organ without failing consult (fail-open)."""
    try:
        from fractalpus.bus_cells import _deps as _bus_deps

        rec_fn = getattr(_bus_deps, "record_degraded_organ", None)
        if callable(rec_fn):
            rec_fn(organ, exc, context=context, ops_dir=ops_dir)
            return
    except Exception:
        pass
    if os.environ.get("FRACTALPUS_QUIET_DEGRADED_ORGANS") == "1":
        return
    try:
        ctx = context or "rsi.consult"
        sys.stderr.write(f"[degraded-organ] {organ} ({ctx}): {type(exc).__name__}: {exc}\n")
    except Exception:
        pass


def _safe_load_json(path: Path) -> Any:
    try:
        if not path.is_file():
            return None
        return json.loads(
            path.read_text(encoding="utf-8-sig", errors="replace"),
            parse_constant=_reject_non_finite_constant,
        )
    except (OSError, ValueError, TypeError) as exc:
        _log_degraded_organ("rsi_consult_json", exc, context=f"load:{path.name}")
        return None


def _truncate_text(text: str, budget: int) -> str:
    if budget <= 0 or not text:
        return ""
    if len(text) <= budget:
        return text
    if budget <= 3:
        return text[:budget]
    return text[: budget - 3].rstrip() + "..."


def _glob_matches_hint(owned_globs: list[str], candidate_text: str) -> bool:
    low = candidate_text.lower()
    for g in owned_globs:
        g_norm = g.lower().replace("\\", "/").strip()
        if not g_norm:
            continue
        stem = g_norm.replace("*", "").replace("?", "").strip("/")
        if stem and len(stem) >= 3 and stem in low:
            return True
        basename = os.path.basename(stem)
        if basename and len(basename) >= 3 and basename in low:
            return True
    return False


def _score_entry(
    entry_text: str,
    query_tokens: set[str],
    owned_globs: list[str],
    role: str,
    tags: list[str],
) -> int:
    if not entry_text:
        return 0
    low = entry_text.lower()
    score = 0
    if _glob_matches_hint(owned_globs, low):
        score += 5
    if role and len(role) >= 2 and role.lower() in low:
        score += 3
    for tag in tags:
        t = tag.lower()
        if len(t) >= 2 and t in low:
            score += 3
    if query_tokens:
        entry_tokens = _tokenize(low)
        overlap = query_tokens & entry_tokens
        score += min(len(overlap), 8)
    return score


def _collect_hipporag_scars(
    ops_dir: Path,
    query_text: str,
    owned_globs: list[str],
    budget: int,
    deadline: float,
) -> tuple[list[tuple[float, str, str]], dict[str, Any]]:
    """Rank active bi-temporal scars & clues via HippoRAG-2 PPR within budget/deadline."""
    t_start = time.monotonic()
    meta: dict[str, Any] = {
        "enabled": True,
        "count": 0,
        "ppr_hits": 0,
        "causal_graph_count": 0,
        "graveyard_g1_count": 0,
        "blackboard_g1_count": 0,
        "pyramid_count": 0,
        "sources": [],
        "duration_ms": 0.0,
        "degraded": [],
    }
    if budget <= 0 or time.monotonic() >= deadline or not ops_dir.is_dir():
        meta["duration_ms"] = round((time.monotonic() - t_start) * 1000.0, 3)
        return [], meta

    causal_mem_path = ops_dir / "causal_memory.jsonl"
    graveyard_jsonl_path = ops_dir / "graveyard.jsonl"
    causal_gy_json = ops_dir / "causal_graveyard.json"
    bb_g1_json = ops_dir / "blackboard_g1.json"
    pyramid_jsonl = ops_dir / "research" / "prior_art_pyramid.jsonl"

    has_causal = causal_mem_path.is_file() or graveyard_jsonl_path.is_file()
    has_gy_g1 = causal_gy_json.is_file()
    has_bb_g1 = bb_g1_json.is_file()
    has_pyramid = pyramid_jsonl.is_file()

    if not (has_causal or has_gy_g1 or has_bb_g1 or has_pyramid):
        meta["duration_ms"] = round((time.monotonic() - t_start) * 1000.0, 3)
        return [], meta

    try:
        from fractalpus.research.bitemporal_pyramid import BiTemporalHypergraph
    except Exception as exc:
        meta["enabled"] = False
        meta["degraded"].append(f"bitemporal_pyramid:{type(exc).__name__}")
        _log_degraded_organ("hipporag_hypergraph", exc, context="consult", ops_dir=ops_dir)
        meta["duration_ms"] = round((time.monotonic() - t_start) * 1000.0, 3)
        return [], meta

    graph = BiTemporalHypergraph()

    if has_causal and time.monotonic() < deadline:
        try:
            from fractalpus.rsi.causal_memory import query_active_scars

            active_nodes = query_active_scars(ops_dir)
            for node in active_nodes:
                tags_combined = list(node.file_scope) + [
                    str(t) for t in (node.metadata.get("tags") or ()) if t
                ]
                graph.add_record(
                    {
                        "record_id": node.node_id,
                        "kind": node.kind,
                        "summary": node.claim,
                        "t_valid": node.valid_from_utc,
                        "t_invalid": node.valid_until_utc,
                        "t_tx_ingested": node.recorded_utc,
                        "parent_record_ids": list(node.causal_parent_ids),
                        "tags": tags_combined,
                    }
                )
            meta["causal_graph_count"] = len(active_nodes)
            if active_nodes:
                meta["sources"].append("causal_memory")
        except Exception as exc:
            meta["degraded"].append(f"causal_memory:{type(exc).__name__}")
            _log_degraded_organ("causal_memory", exc, context="consult", ops_dir=ops_dir)

    if has_gy_g1 and time.monotonic() < deadline:
        try:
            from fractalpus.blackboard_g1 import CausalGraveyard

            gy = CausalGraveyard.load(causal_gy_json)
            active_scars = gy.query_active()
            for scar in active_scars:
                graph.add_record(scar)
            meta["graveyard_g1_count"] = len(active_scars)
            if active_scars:
                meta["sources"].append("causal_graveyard")
        except Exception as exc:
            meta["degraded"].append(f"causal_graveyard:{type(exc).__name__}")
            _log_degraded_organ("causal_graveyard", exc, context="consult", ops_dir=ops_dir)

    if has_bb_g1 and time.monotonic() < deadline:
        try:
            from fractalpus.blackboard_g1 import StigmergicBlackboard

            bb = StigmergicBlackboard.load(bb_g1_json)
            entries = bb.query_ranked(k=10)
            for entry in entries:
                graph.add_record(
                    {
                        "record_id": entry.artifact_id,
                        "kind": entry.kind,
                        "summary": entry.summary,
                        "t_valid": entry.created_at,
                        "t_tx_ingested": entry.created_at,
                        "tags": list(entry.scope_tags),
                    }
                )
            meta["blackboard_g1_count"] = len(entries)
            if entries:
                meta["sources"].append("blackboard_g1")
        except Exception as exc:
            meta["degraded"].append(f"blackboard_g1:{type(exc).__name__}")
            _log_degraded_organ("blackboard_g1", exc, context="consult", ops_dir=ops_dir)

    if has_pyramid and time.monotonic() < deadline:
        try:
            loaded_pyr = graph.load_jsonl(pyramid_jsonl)
            meta["pyramid_count"] = loaded_pyr
            if loaded_pyr:
                meta["sources"].append("prior_art_pyramid")
        except Exception as exc:
            meta["degraded"].append(f"prior_art_pyramid:{type(exc).__name__}")
            _log_degraded_organ("prior_art_pyramid", exc, context="consult", ops_dir=ops_dir)

    if not graph.records:
        meta["duration_ms"] = round((time.monotonic() - t_start) * 1000.0, 3)
        return [], meta

    effective_query = " ".join(part for part in (query_text, *owned_globs) if part).strip()
    ranked: list[tuple[float, str, str]] = []
    try:
        if effective_query:
            hits = graph.ppr_recall(effective_query, hops=2, top_k=8)
            meta["ppr_hits"] = len(hits)
            for hit in hits:
                rec = hit.record
                if not _is_finite_number(hit.score):
                    _log_degraded_organ(
                        "hipporag_ppr_recall",
                        ValueError(f"non-finite PPR score for {rec.record_id}: {hit.score!r}"),
                        context="consult",
                        ops_dir=ops_dir,
                    )
                    continue
                snippet = " ".join(rec.summary.split())
                line = _truncate_text(f"- [{rec.record_id}] {snippet}".strip(), 180)
                # Scale PPR rank into a comparable range so strong PPR hits rank near top
                ranked.append((float(hit.score) * 100.0 + 4.0, rec.record_id, line))
        else:
            active_recs = graph.active_records()
            active_recs.sort(key=lambda r: (r.t_valid, r.record_id), reverse=True)
            for idx, rec in enumerate(active_recs[:6]):
                snippet = " ".join(rec.summary.split())
                line = _truncate_text(f"- [{rec.record_id}] {snippet}".strip(), 180)
                ranked.append((float(6 - idx), rec.record_id, line))
    except Exception as exc:
        meta["degraded"].append(f"ppr_recall:{type(exc).__name__}")
        _log_degraded_organ("hipporag_ppr_recall", exc, context="consult", ops_dir=ops_dir)

    meta["count"] = len(ranked)
    meta["duration_ms"] = round((time.monotonic() - t_start) * 1000.0, 3)
    return ranked, meta


def _collect_scars(
    ops_dir: Path,
    query_tokens: set[str],
    owned_globs: list[str],
    role: str,
    tags: list[str],
    budget: int,
    *,
    query_text: str = "",
    deadline: float | None = None,
    hipporag_out: dict[str, Any] | None = None,
    is_coordinator: bool = False,
    exclude_scar_ids: set[str] | None = None,
    max_items: int = 5,
) -> str:
    if budget <= 0:
        return ""
    eff_deadline = deadline if deadline is not None else (time.monotonic() + DEFAULT_BUDGET_MS / 1000.0)
    eff_query_text = query_text or " ".join(sorted(query_tokens) + [role] + tags).strip()
    hippo_ranked, hippo_meta = _collect_hipporag_scars(
        ops_dir,
        eff_query_text,
        owned_globs,
        budget,
        eff_deadline,
    )
    if hipporag_out is not None:
        hipporag_out.clear()
        hipporag_out.update(hippo_meta)

    data = _safe_load_json(ops_dir / "graveyard_scars_index.json")

    raw_items: list[tuple[str, dict[str, Any]]] = []
    if isinstance(data, dict):
        container = data.get("scars")
        if isinstance(container, dict):
            for k, v in container.items():
                if isinstance(v, dict):
                    raw_items.append((str(k), v))
                elif isinstance(v, str):
                    raw_items.append((str(k), {"summary": v}))
        elif isinstance(container, list):
            for i, v in enumerate(container):
                if isinstance(v, dict):
                    raw_items.append((str(v.get("id") or v.get("scar_id") or f"scar-{i}"), v))
        else:
            for k, v in data.items():
                if isinstance(v, dict):
                    raw_items.append((str(k), v))
    elif isinstance(data, list):
        for i, v in enumerate(data):
            if isinstance(v, dict):
                raw_items.append((str(v.get("id") or v.get("scar_id") or f"scar-{i}"), v))

    if data is None or not raw_items:
        raw_items = _load_graveyard_scars(
            ops_dir,
            tail_bytes=_GRAVEYARD_FALLBACK_TAIL_BYTES,
            max_records=_MAX_GRAVEYARD_FALLBACK_RECORDS,
        )
    if not raw_items and not hippo_ranked:
        return ""

    has_query = bool(query_tokens or owned_globs or role or tags)
    excluded_lower = {s.lower() for s in (exclude_scar_ids or set())}
    by_label: dict[str, tuple[float, str]] = {}
    for h_score, h_label, h_line in hippo_ranked:
        h_low = h_label.lower()
        if h_low in excluded_lower:
            continue
        if is_coordinator and h_low.startswith("scar-autophagy-"):
            continue
        prev = by_label.get(h_label)
        if prev is None or h_score > prev[0]:
            by_label[h_label] = (h_score, h_line)

    for key, entry in raw_items:
        if not _is_active_scar(entry):
            continue
        label = str(entry.get("id") or entry.get("scar_id") or key).strip()
        label_low = label.lower()
        if label_low in excluded_lower:
            continue
        if is_coordinator and label_low.startswith("scar-autophagy-"):
            continue

        advice = str(entry.get("antibody_advice") or entry.get("advice") or "").strip()
        symptom = str(entry.get("symptom") or "").strip()
        cmd_regex = str(entry.get("cmd_regex") or entry.get("regex") or "").strip()
        primary_title = str(
            entry.get("title")
            or entry.get("rule")
            or entry.get("summary")
            or entry.get("lesson")
            or entry.get("reason")
            or ""
        ).strip()
        title = primary_title or advice or symptom
        scope = " ".join(
            str(x)
            for x in (
                entry.get("globs") or entry.get("paths") or entry.get("scope") or []
            )
            if isinstance(x, (str, int, float))
        )
        entry_tags = " ".join(
            str(x) for x in (entry.get("tags") or []) if isinstance(x, str)
        )
        haystack = f"{key} {title} {symptom} {advice} {cmd_regex} {scope} {entry_tags}".strip()
        score = float(_score_entry(haystack, query_tokens, owned_globs, role, tags))
        if has_query and score <= 0:
            continue
        label = str(entry.get("id") or entry.get("scar_id") or key).strip()
        if primary_title and advice and primary_title != advice:
            snippet = f"{title} — {advice}"
        else:
            snippet = title if title else haystack
        line = f"- [{label}] {snippet}".strip()
        line = " ".join(line.split())
        trunc_line = _truncate_text(line, 180)
        prev = by_label.get(label)
        if prev is None:
            by_label[label] = (score, trunc_line)
        else:
            # Blend lexical score with HippoRAG-2 PPR rank, keeping richer formatted line
            best_line = trunc_line if len(trunc_line) >= len(prev[1]) else prev[1]
            by_label[label] = (prev[0] + score, best_line)

    if not by_label:
        return ""

    scored = sorted(by_label.values(), key=lambda item: (-item[0], item[1]))[: max(1, int(max_items))]
    lines: list[str] = ["### Active Scars"]
    used = len(lines[0])
    for _, line in scored:
        add_len = 1 + len(line)
        if used + add_len > budget:
            if len(lines) == 1:
                remaining = budget - used - 1
                if remaining > 10:
                    lines.append(_truncate_text(line, remaining))
            break
        lines.append(line)
        used += add_len
    return "\n".join(lines) if len(lines) > 1 else ""


def _is_ephemeral_jit_smartscript(sid: str, entry: dict[str, Any] | None = None) -> bool:
    """Return True for unpromoted auto-compiled JIT SmartScripts."""
    if isinstance(entry, dict):
        if entry.get("promoted") is True:
            return False
        tier = str(entry.get("tier") or "").strip().lower()
        if tier in {"graduated", "promoted", "curated", "canonical"}:
            return False
        status = str(entry.get("status") or "").strip().lower()
        if status in {"promoted", "graduated"}:
            return False

    sid_lower = sid.strip().lower()
    if sid_lower.startswith("jit-") or "-jit-" in sid_lower:
        return True

    if isinstance(entry, dict):
        for field in ("origin", "source", "kind", "provenance"):
            val = str(entry.get(field) or "").strip().lower()
            if val and ("autonomic_jit" in val or "jit_distill" in val or val in {"jit", "autonomic-jit"}):
                return True
        workflow_name = str(entry.get("workflow_name") or "").strip().lower()
        if workflow_name.startswith("autonomic jit "):
            return True

    return False


def _collect_smartscripts(
    ops_dir: Path,
    query_tokens: set[str],
    owned_globs: list[str],
    role: str,
    tags: list[str],
    budget: int,
    *,
    is_coordinator: bool = False,
    max_items: int = 4,
) -> str:
    if budget <= 0:
        return ""
    data = _safe_load_json(ops_dir / "smartscripts" / "capability_index.json")

    raw_items: list[tuple[str, dict[str, Any]]] = []
    if isinstance(data, dict):
        container: Any = None
        for ckey in ("scripts", "capabilities", "skills"):
            val = data.get(ckey)
            if isinstance(val, (dict, list)):
                container = val
                break
        if isinstance(container, dict):
            for k, v in container.items():
                if isinstance(v, dict):
                    raw_items.append((str(k), v))
        elif isinstance(container, list):
            for i, v in enumerate(container):
                if isinstance(v, dict):
                    raw_items.append(
                        (
                            str(
                                v.get("id")
                                or v.get("skill_id")
                                or v.get("name")
                                or f"script-{i}"
                            ),
                            v,
                        )
                    )
        else:
            for k, v in data.items():
                if isinstance(v, dict):
                    raw_items.append((str(k), v))
    elif isinstance(data, list):
        for i, v in enumerate(data):
            if isinstance(v, dict):
                raw_items.append(
                    (
                        str(
                            v.get("id")
                            or v.get("skill_id")
                            or v.get("name")
                            or f"script-{i}"
                        ),
                        v,
                    )
                )

    if data is None or not raw_items:
        raw_items = _scan_smartscripts_fallback(ops_dir)
    if not raw_items:
        return ""

    has_query = bool(query_tokens or owned_globs or role or tags)
    scored: list[tuple[int, str]] = []
    for key, entry in raw_items:
        if _is_unhealthy_script(entry):
            continue

        sid = str(
            entry.get("skill_id") or entry.get("id") or entry.get("name") or key
        ).strip()
        if _is_ephemeral_jit_smartscript(sid, entry):
            continue
        if is_coordinator and _is_language_smartscript(sid, entry):
            continue

        name = str(
            entry.get("name") or entry.get("id") or entry.get("skill_id") or key
        ).strip()
        desc = str(
            entry.get("description")
            or entry.get("summary")
            or entry.get("capability")
            or entry.get("workflow_name")
            or entry.get("title")
            or ""
        ).strip()
        entry_tags = " ".join(
            str(x) for x in (entry.get("tags") or []) if isinstance(x, str)
        )
        cmd_parts: list[str] = []
        base_cmd = str(
            entry.get("command")
            or entry.get("entrypoint")
            or entry.get("script_filename")
            or ""
        ).strip()
        if base_cmd:
            cmd_parts.append(base_cmd)
        steps = entry.get("steps")
        if isinstance(steps, list) and steps and isinstance(steps[0], dict):
            first_action = str(steps[0].get("action") or "").strip()
            if first_action and first_action != base_cmd:
                cmd_parts.append(first_action)
        cmd = " ".join(cmd_parts)
        haystack = f"{name} {desc} {entry_tags} {cmd}".strip()
        score = _score_entry(haystack, query_tokens, owned_globs, role, tags)
        if has_query and score <= 0:
            continue
        line = f"- {name}: {desc}" if desc else f"- {name}"
        line = " ".join(line.split())
        scored.append((score, _truncate_text(line, 120)))

    if not scored:
        return ""

    scored.sort(key=lambda item: (-item[0], item[1]))
    scored = scored[: max(1, int(max_items))]
    lines: list[str] = ["### SmartScripts"]
    used = len(lines[0])
    for _, line in scored:
        add_len = 1 + len(line)
        if used + add_len > budget:
            if len(lines) == 1:
                remaining = budget - used - 1
                if remaining > 10:
                    lines.append(_truncate_text(line, remaining))
            break
        lines.append(line)
        used += add_len
    return "\n".join(lines) if len(lines) > 1 else ""


def _collect_prior_art(
    repo_root: Path,
    ops_dir: Path,
    query_tokens: set[str],
    owned_globs: list[str],
    role: str,
    tags: list[str],
    budget: int,
    deadline: float,
) -> str:
    if budget <= 0 or time.monotonic() >= deadline:
        return ""

    scored: list[tuple[int, str]] = []

    lineage_path = ops_dir / "rsi" / "lineage.jsonl"
    if lineage_path.is_file() and time.monotonic() < deadline:
        records = read_jsonl_safe(lineage_path, tail_bytes=32768)
        for rec in reversed(records[-50:]):
            if time.monotonic() >= deadline:
                break
            summary = str(
                rec.get("summary")
                or rec.get("title")
                or rec.get("lesson")
                or rec.get("hypothesis")
                or ""
            ).strip()
            rec_id = str(rec.get("id") or rec.get("patch_id") or "").strip()
            haystack = f"{rec_id} {summary}".strip()
            score = _score_entry(haystack, query_tokens, owned_globs, role, tags)
            if score > 0 and summary:
                label = f"[{rec_id}] " if rec_id else ""
                line = " ".join(f"- {label}{summary}".split())
                scored.append((score + 1, _truncate_text(line, 110)))

    pcp_dir = repo_root / "pcp"
    if pcp_dir.is_dir() and time.monotonic() < deadline:
        count = 0
        try:
            for dirpath, dirnames, filenames in os.walk(pcp_dir):
                dirnames[:] = sorted(dirnames)
                if time.monotonic() >= deadline or count >= 120:
                    break
                for fname in sorted(filenames):
                    count += 1
                    if count > 120 or time.monotonic() >= deadline:
                        break
                    if not fname.endswith(".md"):
                        continue
                    fpath = Path(dirpath) / fname
                    try:
                        rel = fpath.relative_to(repo_root).as_posix()
                    except ValueError:
                        rel = fname
                    score = _score_entry(rel, query_tokens, owned_globs, role, tags)
                    if score > 0:
                        scored.append((score, _truncate_text(f"- {rel}", 100)))
        except OSError:
            pass

    if not scored:
        return ""

    seen: set[str] = set()
    scored.sort(key=lambda item: (-item[0], item[1]))
    lines: list[str] = ["### Prior Art"]
    used = len(lines[0])
    for _, line in scored:
        if line in seen:
            continue
        seen.add(line)
        add_len = 1 + len(line)
        if used + add_len > budget:
            if len(lines) == 1:
                remaining = budget - used - 1
                if remaining > 10:
                    lines.append(_truncate_text(line, remaining))
            break
        lines.append(line)
        used += add_len
    return "\n".join(lines) if len(lines) > 1 else ""


def _assemble_prompt_block(
    sections: dict[str, str], max_chars: int
) -> str:
    cap = max(0, min(int(max_chars), MAX_TOTAL_CHARS))
    parts = [sections[k] for k in ("scars", "smartscripts", "prior_art") if sections.get(k)]
    if not parts or cap <= len(_HEADER):
        return ""
    body = "\n".join(parts)
    block = _HEADER + body
    if len(block) > cap:
        block = _truncate_text(block, cap)
    return block


def consult_context(
    *,
    repo_root: Path | str,
    ops_dir: Path | str | None = None,
    slot: str = "",
    level: str = "",
    role: str = "",
    owned_globs: Sequence[str] | str = (),
    tags: Sequence[str] | str = (),
    brief_text: str = "",
    wave_id: str | None = None,
    max_chars: int = DEFAULT_CONSULT_MAX_CHARS,
    budget_ms: float = DEFAULT_BUDGET_MS,
    cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
    use_cache: bool = True,
    include_scars: bool = True,
) -> dict[str, Any]:
    """Build a bounded, wave-cached pre-flight context block. Fail-open."""
    if isinstance(max_chars, bool) or not _is_finite_number(max_chars):
        raise ValueError(f"invalid max_chars: {max_chars!r}")
    if not _is_finite_number(budget_ms):
        raise ValueError(f"non-finite budget_ms: {budget_ms!r}")
    if not _is_finite_number(cache_ttl_s):
        raise ValueError(f"non-finite cache_ttl_s: {cache_ttl_s!r}")

    t0 = time.monotonic()
    globs_list = _as_list(owned_globs)
    tags_list = _as_list(tags)
    safe_wave_id = _derive_wave_id(slot, globs_list, wave_id)
    effective_cap = max(0, min(int(max_chars), MAX_TOTAL_CHARS))
    budget_ms_f = float(budget_ms)

    empty_sections = {"scars": "", "smartscripts": "", "prior_art": ""}
    empty_hipporag: dict[str, Any] = {
        "enabled": bool(include_scars),
        "count": 0,
        "ppr_hits": 0,
        "causal_graph_count": 0,
        "graveyard_g1_count": 0,
        "blackboard_g1_count": 0,
        "pyramid_count": 0,
        "sources": [],
        "duration_ms": 0.0,
        "degraded": [],
    }
    if effective_cap <= 0 or budget_ms_f <= 0.0:
        return {
            "prompt_block": "",
            "cache_hit": False,
            "duration_ms": round((time.monotonic() - t0) * 1000.0, 3),
            "chars": 0,
            "sections": dict(empty_sections),
            "wave_id": safe_wave_id,
            "hipporag_scars": dict(empty_hipporag),
        }
    deadline = t0 + max(0.01, budget_ms_f / 1000.0)
    try:
        repo_path = Path(repo_root)
        ops_path = Path(ops_dir) if ops_dir is not None else (repo_path / ".ops")

        digest = sha256_canonical_json(
            {
                "slot": slot,
                "level": level,
                "role": role,
                "owned_globs": sorted(globs_list),
                "tags": sorted(tags_list),
                "brief_text": brief_text,
                "max_chars": effective_cap,
                "include_scars": bool(include_scars),
            }
        )[:12]
        cache_path = ops_path / "rsi" / "consult_cache" / f"{safe_wave_id}_{digest}.json"
        live_sig = _index_sig(ops_path)

        if use_cache and cache_path.is_file():
            cached = _safe_load_json(cache_path)
            if isinstance(cached, dict):
                cached_ts = cached.get("created_at")
                cached_sig = cached.get("index_sig")
                age_ok = (
                    _is_finite_number(cached_ts)
                    and (time.time() - float(cached_ts)) <= float(cache_ttl_s)
                )
                if age_ok and cached_sig == live_sig:
                    block = str(cached.get("prompt_block") or "")
                    if len(block) > effective_cap:
                        block = _truncate_text(block, effective_cap)
                    sections = cached.get("sections")
                    if not isinstance(sections, dict):
                        sections = dict(empty_sections)
                    cached_hippo = cached.get("hipporag_scars")
                    hippo_meta = (
                        dict(cached_hippo)
                        if isinstance(cached_hippo, dict)
                        else dict(empty_hipporag)
                    )
                    _emit_rsi_decision_effect(
                        surface="session_start",
                        event="rsi.consult.context_enriched",
                        consumer_id="org_bus.launch_brief_consumer",
                        activation_mechanism="fractalpus.rsi.consult:consult_context",
                        before=f"wave={safe_wave_id}",
                        after=f"chars={len(block)}:cache_hit=True",
                        receipt_id=f"consult:{safe_wave_id}:{digest}",
                        effective=True,
                        ops_dir=ops_path,
                        detail={"wave_id": safe_wave_id, "cache_hit": True, "chars": len(block)},
                    )
                    return {
                        "prompt_block": block,
                        "cache_hit": True,
                        "duration_ms": round((time.monotonic() - t0) * 1000.0, 3),
                        "chars": len(block),
                        "sections": {
                            "scars": str(sections.get("scars") or ""),
                            "smartscripts": str(sections.get("smartscripts") or ""),
                            "prior_art": str(sections.get("prior_art") or ""),
                        },
                        "wave_id": safe_wave_id,
                        "hipporag_scars": hippo_meta,
                    }

        is_coord = _is_coordinator_lane(level, role)
        existing_scar_ids = _extract_existing_scar_ids(brief_text)
        query_tokens = _tokenize(slot, level, role, *globs_list, *tags_list, brief_text)
        query_text = " ".join(
            str(x) for x in (slot, level, role, *globs_list, *tags_list, brief_text) if x
        ).strip()
        hipporag_meta: dict[str, Any] = dict(empty_hipporag)
        scars = (
            _collect_scars(
                ops_path,
                query_tokens,
                globs_list,
                role,
                tags_list,
                SCARS_CHAR_BUDGET,
                query_text=query_text,
                deadline=deadline,
                hipporag_out=hipporag_meta,
                is_coordinator=is_coord,
                exclude_scar_ids=existing_scar_ids,
                max_items=3 if is_coord else 5,
            )
            if include_scars
            else ""
        )
        smartscripts = _collect_smartscripts(
            ops_path,
            query_tokens,
            globs_list,
            role,
            tags_list,
            SMARTSCRIPTS_CHAR_BUDGET,
            is_coordinator=is_coord,
            max_items=3 if is_coord else 4,
        )
        prior_art = _collect_prior_art(
            repo_path,
            ops_path,
            query_tokens,
            globs_list,
            role,
            tags_list,
            PRIOR_ART_CHAR_BUDGET,
            deadline,
        )
        sections = {
            "scars": scars,
            "smartscripts": smartscripts,
            "prior_art": prior_art,
        }
        prompt_block = _assemble_prompt_block(sections, effective_cap)

        if use_cache:
            try:
                atomic_write_json(
                    cache_path,
                    {
                        "schema_version": "1.1",
                        "wave_id": safe_wave_id,
                        "created_at": time.time(),
                        "index_sig": live_sig,
                        "sections": sections,
                        "prompt_block": prompt_block,
                        "hipporag_scars": hipporag_meta,
                    },
                )
            except OSError:
                pass

        _emit_rsi_decision_effect(
            surface="session_start",
            event="rsi.consult.context_enriched",
            consumer_id="org_bus.launch_brief_consumer",
            activation_mechanism="fractalpus.rsi.consult:consult_context",
            before=f"wave={safe_wave_id}",
            after=f"chars={len(prompt_block)}:cache_hit=False",
            receipt_id=f"consult:{safe_wave_id}:{digest}",
            effective=True,
            ops_dir=ops_path,
            detail={"wave_id": safe_wave_id, "cache_hit": False, "chars": len(prompt_block)},
        )
        return {
            "prompt_block": prompt_block,
            "cache_hit": False,
            "duration_ms": round((time.monotonic() - t0) * 1000.0, 3),
            "chars": len(prompt_block),
            "sections": sections,
            "wave_id": safe_wave_id,
            "hipporag_scars": hipporag_meta,
        }
    except Exception as exc:
        _log_degraded_organ("rsi_consult", exc, context="consult_context")
        _emit_rsi_decision_effect(
            surface="session_start",
            event="rsi.consult.context_enriched",
            consumer_id="org_bus.launch_brief_consumer",
            activation_mechanism="fractalpus.rsi.consult:consult_context",
            before=f"wave={safe_wave_id}",
            after=f"error={type(exc).__name__}",
            receipt_id=f"consult:{safe_wave_id}:error",
            effective=False,
            crashed=True,
            ops_dir=ops_dir,
            detail={"wave_id": safe_wave_id, "error": type(exc).__name__},
        )
        return {
            "prompt_block": "",
            "cache_hit": False,
            "duration_ms": round((time.monotonic() - t0) * 1000.0, 3),
            "chars": 0,
            "sections": dict(empty_sections),
            "wave_id": safe_wave_id,
            "hipporag_scars": dict(empty_hipporag),
        }


def enrich_launch_brief(
    repo_root: Path | str,
    ops_dir: Path | str,
    slot: str,
    level: str,
    role: str,
    owned_globs: Sequence[str] | str,
    tags: Sequence[str] | str,
    brief_text: str,
    wave_id: str | None = None,
) -> str:
    """Append bounded organism context to a launch brief. Fail-open."""
    out = brief_text
    effective = False
    error_name = ""
    try:
        already_has_scars = "## Relevant Graveyard Scars" in brief_text
        result = consult_context(
            repo_root=repo_root,
            ops_dir=ops_dir,
            slot=slot,
            level=level,
            role=role,
            owned_globs=owned_globs,
            tags=tags,
            brief_text=brief_text,
            wave_id=wave_id,
            include_scars=not already_has_scars,
        )
        block = str(result.get("prompt_block") or "")
        if not block:
            out = brief_text
        else:
            if len(block) > MAX_TOTAL_CHARS:
                block = _truncate_text(block, MAX_TOTAL_CHARS)
            out = f"{brief_text}\n\n{block}"
        effective = True
    except Exception as exc:
        out = brief_text
        effective = False
        error_name = type(exc).__name__
    _emit_rsi_decision_effect(
        surface="session_start",
        event="rsi.consult.context_enriched",
        consumer_id="org_bus.launch_brief_consumer",
        activation_mechanism="fractalpus.rsi.consult:enrich_launch_brief",
        before=f"brief_chars={len(brief_text)}",
        after=f"enriched_chars={len(out)}" if effective else f"error={error_name}",
        receipt_id=f"enrich:{slot}:{wave_id or 'default'}" + ("" if effective else ":error"),
        effective=effective,
        crashed=not effective,
        ops_dir=ops_dir,
        detail={"slot": slot, "wave_id": wave_id or "default"},
    )
    return out
