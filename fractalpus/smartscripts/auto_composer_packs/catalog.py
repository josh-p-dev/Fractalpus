"""Curated Auto-Composer portal pack catalog, validator, and fast command matcher.

Pure Python 3.10+ stdlib at module import time. Heavy compiler/validator modules
(``fractalpus.smartscripts.auto_composer`` and ``fractalpus.smartscripts.dag``)
are lazy-imported *only* inside :func:`validate_curated_portal_packs` so lookups
and regex matching in ``adhoc_interceptor.py`` stay sub-millisecond with zero
heavy import overhead.
"""

from __future__ import annotations

from collections.abc import Mapping
import copy
import hashlib
from importlib import resources
import json
from pathlib import Path
import re
import threading
from typing import Any

CURATED_PORTAL_PACK_IDS: tuple[str, ...] = (
    "pre-pr-full-gate",
    "perturbation-jev-audit",
    "strangler-cell-verify",
    "release-activation-parity",
)

_CURATED_PACK_ID_SET: frozenset[str] = frozenset(CURATED_PORTAL_PACK_IDS)
_PACKS_DIR: Path = Path(__file__).resolve().parent
_EXPECTED_EMBEDDED_S2_MODEL = "deepseek/deepseek-v4.1-flash-1214"
_EXPECTED_TRI_STATE_OUTCOMES: frozenset[str] = frozenset({"act", "escalate", "hold"})

_CACHE_LOCK = threading.Lock()
# Maps pack_id -> (cache_key, parsed_dict) where cache_key = (str(path), st_mtime_ns, st_size)
_PACK_CACHE: dict[str, tuple[tuple[str, int, int], dict[str, Any]]] = {}

_PACK_SAVINGS_ESTIMATES: dict[str, dict[str, float | int]] = {
    "pre-pr-full-gate": {
        "estimated_usd_saved": 0.45,
        "estimated_tokens_saved": 24000,
        "estimated_ms_saved": 18500,
    },
    "perturbation-jev-audit": {
        "estimated_usd_saved": 0.62,
        "estimated_tokens_saved": 32000,
        "estimated_ms_saved": 26000,
    },
    "determinism-collapse-audit": {
        "estimated_usd_saved": 0.56,
        "estimated_tokens_saved": 29000,
        "estimated_ms_saved": 22500,
    },
    "strangler-cell-verify": {
        "estimated_usd_saved": 0.54,
        "estimated_tokens_saved": 28000,
        "estimated_ms_saved": 21000,
    },
    "release-activation-parity": {
        "estimated_usd_saved": 0.58,
        "estimated_tokens_saved": 30000,
        "estimated_ms_saved": 24000,
    },
}

# Pre-compiled stdlib regexes for fast, zero-I/O ad-hoc shell chain matching.
_COMPOUND_OP_RE = re.compile(r"(?:&&|\|\||;|\||\r?\n|\bthen\b)")
_CANONICAL_PREFIX_RE = re.compile(r"^fractalpus(?:\s|$)", re.IGNORECASE)

# Domain token patterns (simple word-boundary / literal patterns to avoid backtracking).
_RUFF_RE = re.compile(r"\bruff\b", re.IGNORECASE)
_PYTEST_RE = re.compile(r"\bpytest\b", re.IGNORECASE)
_GH_PR_CREATE_RE = re.compile(r"\bgh\s+pr\s+create\b", re.IGNORECASE)
_CHECK_WIRING_RE = re.compile(r"check_organ_wiring(?:\.py)?", re.IGNORECASE)
_ANTI_THEATER_RE = re.compile(r"anti_theater_guard(?:\.py)?", re.IGNORECASE)

_PERTURBATION_RE = re.compile(r"(?:^|[^a-z0-9])perturbation", re.IGNORECASE)
_JEV_RE = re.compile(r"(?:^|[^a-z0-9])jev(?:[^a-z0-9]|$)", re.IGNORECASE)
_AUDIT_CALIBRATE_RE = re.compile(r"(?:^|[^a-z0-9])(?:audit|calibrat[a-z]*)", re.IGNORECASE)
_MUTATION_RE = re.compile(r"(?:^|[^a-z0-9])mutation", re.IGNORECASE)

_DETERMINISM_COLLAPSE_RE = re.compile(
    r"(?:^|[^a-z0-9])determinism[-_ ]collapse(?:[^a-z0-9]|$)", re.IGNORECASE
)
_DET_AUDIT_ACTION_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:audit[a-z]*|scan|detect|jev)(?:[^a-z0-9]|$)", re.IGNORECASE
)

_STRANGLER_RE = re.compile(r"(?:^|[^a-z0-9])strangler", re.IGNORECASE)
_VERIFY_CHECK_RE = re.compile(r"(?:^|[^a-z0-9])(?:verify|check)(?:[^a-z0-9]|$)", re.IGNORECASE)
_CELL_RE = re.compile(r"(?:^|[^a-z0-9])cell(?:s|ular)?(?:[^a-z0-9]|$)|--cell\b", re.IGNORECASE)
_GOD_FILE_OR_ARCH_RE = re.compile(r"god_file|(?:^|[^a-z0-9])architect(?:[^a-z0-9]|$)", re.IGNORECASE)

_PIP_INSTALL_RE = re.compile(r"\bpip\s+install\b", re.IGNORECASE)
_WHEEL_RE = re.compile(r"(?:^|[^a-z0-9])wheel(?:[^a-z0-9]|$)|\.whl(?:[^a-z0-9]|$)", re.IGNORECASE)
_EMPTY_PYTHONPATH_RE = re.compile(r"""PYTHONPATH\s*=\s*(?:""|''|(?:\s|$))""")
_GIT_TAG_RE = re.compile(r"\bgit\s+tag\b", re.IGNORECASE)
_RELEASE_RE = re.compile(r"(?:^|[^a-z0-9])release(?:[^a-z0-9]|$)", re.IGNORECASE)
_PYPROJECT_RE = re.compile(r"pyproject\.toml", re.IGNORECASE)
_BUILD_RE = re.compile(r"\bpython(?:3)?\s+-m\s+build\b|\bbuild\b", re.IGNORECASE)
_TWINE_RE = re.compile(r"\btwine\b", re.IGNORECASE)
_PARITY_RE = re.compile(r"(?:^|[^a-z0-9])parity(?:[^a-z0-9]|$)", re.IGNORECASE)

# Parameter extractors.
_PR_ARG_RE = re.compile(r"(?:--pr\s+|\bgh\s+pr\s+\w+\s+|#)(\d{1,7})\b", re.IGNORECASE)
_TAG_ARG_RE = re.compile(
    r"\bgit\s+tag\s+(?:-[a-zA-Z]+\s+)*(v?[0-9]+\.[0-9]+[^\s;&|\"']*)", re.IGNORECASE
)
_CELL_ARG_RE = re.compile(r"--cell[=\s]+([A-Za-z0-9._-]+)", re.IGNORECASE)


def _pack_resource(pack_id: str) -> Any:
    filename = f"{pack_id}.portal.json"
    pkg_name = __package__ or "fractalpus.smartscripts.auto_composer_packs"
    try:
        res = resources.files(pkg_name).joinpath(filename)
        if res.is_file():
            return res
    except (ModuleNotFoundError, TypeError, AttributeError, ValueError, OSError):
        pass
    return _PACKS_DIR / filename


def _pack_path(pack_id: str) -> Path:
    return _PACKS_DIR / f"{pack_id}.portal.json"


def _load_pack_cached(pack_id: str) -> dict[str, Any] | None:
    if pack_id not in _CURATED_PACK_ID_SET:
        return None
    res = _pack_resource(pack_id)
    if isinstance(res, Path):
        try:
            st = res.stat()
        except OSError:
            with _CACHE_LOCK:
                _PACK_CACHE.pop(pack_id, None)
            return None
        cache_key = (str(res), st.st_mtime_ns, st.st_size)
    else:
        try:
            is_file = res.is_file()
        except (OSError, AttributeError, TypeError, ValueError):
            is_file = False
        if not is_file:
            with _CACHE_LOCK:
                _PACK_CACHE.pop(pack_id, None)
            return None
        cache_key = (str(res), -1, -1)

    with _CACHE_LOCK:
        cached = _PACK_CACHE.get(pack_id)
        if cached is not None and cached[0] == cache_key:
            return copy.deepcopy(cached[1])

    try:
        parsed = json.loads(res.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None

    with _CACHE_LOCK:
        _PACK_CACHE[pack_id] = (cache_key, parsed)
    return copy.deepcopy(parsed)


def list_curated_portal_packs() -> list[dict[str, Any]]:
    """Return deep copies of all loadable curated portal packs in canonical order."""
    packs: list[dict[str, Any]] = []
    for pack_id in CURATED_PORTAL_PACK_IDS:
        pack = _load_pack_cached(pack_id)
        if pack is not None:
            packs.append(pack)
    return packs


def get_curated_portal_pack(pack_id: str) -> dict[str, Any] | None:
    """Return a deep copy of the curated portal pack matching ``pack_id``, or ``None``."""
    if not isinstance(pack_id, str):
        return None
    normalized = pack_id.strip()
    if normalized not in _CURATED_PACK_ID_SET:
        return None
    return _load_pack_cached(normalized)


def discover_all_portal_pack_ids() -> tuple[str, ...]:
    """Return canonical curated pack IDs followed by any additional ``*.portal.json`` packs."""
    discovered: list[str] = list(CURATED_PORTAL_PACK_IDS)
    seen = set(discovered)
    try:
        extra = sorted(
            path.name[: -len(".portal.json")]
            for path in _PACKS_DIR.glob("*.portal.json")
            if path.is_file()
        )
    except OSError:
        extra = []
    for pack_id in extra:
        if pack_id and pack_id not in seen:
            seen.add(pack_id)
            discovered.append(pack_id)
    return tuple(discovered)


def load_portal_pack(pack_id: str) -> dict[str, Any] | None:
    """Load any curated or auto-discovered ``*.portal.json`` pack by ID."""
    if not isinstance(pack_id, str):
        return None
    normalized = pack_id.strip()
    if not normalized:
        return None
    if normalized in _CURATED_PACK_ID_SET:
        return _load_pack_cached(normalized)
    if normalized not in discover_all_portal_pack_ids():
        return None
    path = _pack_path(normalized)
    try:
        st = path.stat()
    except OSError:
        with _CACHE_LOCK:
            _PACK_CACHE.pop(normalized, None)
        return None
    cache_key = (str(path), st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        cached = _PACK_CACHE.get(normalized)
        if cached is not None and cached[0] == cache_key:
            return copy.deepcopy(cached[1])
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    with _CACHE_LOCK:
        _PACK_CACHE[normalized] = (cache_key, parsed)
    return copy.deepcopy(parsed)


def _validate_single_portal_pack_dict(
    pack: Mapping[str, Any],
    *,
    pack_id: str,
    path_str: str,
    catalog: Any,
    PORTAL_SCHEMA_VERSION: str,
    PLAN_SCHEMA_VERSION: str,
    PortalCompositionV1: Any,
    canonical_json_dumps: Any,
    render_smartscript_v2_dag: Any,
    validate_portal_plan: Any,
) -> dict[str, Any]:
    pack_errors: list[str] = []
    declared_sha: str | None = None
    computed_sha: str | None = None
    node_count = 0
    topo_order: list[str] = []
    composition_depth: int | None = None

    if pack.get("schema_version") != PORTAL_SCHEMA_VERSION:
        pack_errors.append(
            f"schema_version must be {PORTAL_SCHEMA_VERSION!r}, got {pack.get('schema_version')!r}"
        )
    if pack.get("dag_schema_version") != PLAN_SCHEMA_VERSION:
        pack_errors.append(
            f"dag_schema_version must be {PLAN_SCHEMA_VERSION!r}, got {pack.get('dag_schema_version')!r}"
        )

    raw_sha = pack.get("content_sha256")
    declared_sha = raw_sha if isinstance(raw_sha, str) else None
    body_without_sha = {k: v for k, v in pack.items() if k != "content_sha256"}
    computed_sha = hashlib.sha256(
        canonical_json_dumps(body_without_sha).encode("utf-8")
    ).hexdigest()
    if declared_sha != computed_sha:
        pack_errors.append(
            f"content_sha256 mismatch: declared={declared_sha!r}, computed={computed_sha!r}"
        )

    synth_hits = _find_needs_synthesis_true(pack)
    if synth_hits:
        pack_errors.append(
            f"Found disallowed needs_synthesis=true at: {', '.join(synth_hits)}"
        )

    lineage = pack.get("lineage")
    if not isinstance(lineage, Mapping):
        pack_errors.append("lineage must be an object/mapping")
    else:
        if lineage.get("curated_pack") is not True:
            pack_errors.append("lineage.curated_pack must be true")
        if not isinstance(lineage.get("visited_targets"), (list, tuple)):
            pack_errors.append("lineage.visited_targets must be a list")
        depth_val = lineage.get("composition_depth")
        if not isinstance(depth_val, int) or isinstance(depth_val, bool):
            pack_errors.append("lineage.composition_depth must be an integer")

    comp_raw = pack.get("composition")
    comp: Any = None
    if not isinstance(comp_raw, Mapping):
        pack_errors.append("composition must be an object/mapping")
    else:
        try:
            comp = PortalCompositionV1.from_dict(comp_raw)
        except Exception as exc:
            pack_errors.append(f"Failed to parse PortalCompositionV1: {exc}")

    if comp is not None:
        node_count = len(comp.nodes)
        if comp.composition_id != pack_id:
            pack_errors.append(
                f"composition_id mismatch: expected {pack_id!r}, got {comp.composition_id!r}"
            )

        report = validate_portal_plan(comp, catalog=catalog, raise_on_error=False)
        topo_order = list(report.topo_order)
        composition_depth = report.composition_depth
        if not report.valid or report.errors:
            for err in report.errors:
                pack_errors.append(f"validate_portal_plan: {err}")

        embedded_dag = pack.get("smartscript_v2_dag")
        if not isinstance(embedded_dag, Mapping):
            pack_errors.append("smartscript_v2_dag must be an object/mapping")
        elif embedded_dag.get("schema_version") != PLAN_SCHEMA_VERSION:
            pack_errors.append(
                f"smartscript_v2_dag.schema_version must be {PLAN_SCHEMA_VERSION!r}, "
                f"got {embedded_dag.get('schema_version')!r}"
            )

        if report.valid:
            try:
                rendered_dag = render_smartscript_v2_dag(comp, catalog=catalog)
            except Exception as exc:
                pack_errors.append(f"render_smartscript_v2_dag failed: {exc}")
            else:
                if rendered_dag.get("schema_version") != PLAN_SCHEMA_VERSION:
                    pack_errors.append(
                        f"Rendered DAG schema_version must be {PLAN_SCHEMA_VERSION!r}, "
                        f"got {rendered_dag.get('schema_version')!r}"
                    )
                if (
                    isinstance(embedded_dag, Mapping)
                    and rendered_dag.get("schema_version")
                    != embedded_dag.get("schema_version")
                ):
                    pack_errors.append(
                        "Rendered DAG schema_version does not match pack smartscript_v2_dag"
                    )

        has_blood_call = any(
            n.kind == "call" and n.target_id.startswith("blood:")
            for n in comp.nodes
        )
        if not has_blood_call:
            pack_errors.append(
                "Missing required S0 call node with target_id starting with 'blood:'"
            )

        has_jev_gate = any(
            n.kind == "jev_s1"
            and n.target_id == "portal:jev_s1"
            and n.spec.get("wire_type") == "choice"
            and isinstance(n.spec.get("outcomes"), (list, tuple))
            and _EXPECTED_TRI_STATE_OUTCOMES.issubset(set(n.spec["outcomes"]))
            for n in comp.nodes
        )
        if not has_jev_gate:
            pack_errors.append(
                "Missing required jev_s1 node (target_id='portal:jev_s1', "
                "spec.wire_type='choice', outcomes covering act/escalate/hold)"
            )

        has_embedded_s2 = any(
            n.kind == "embedded_s2"
            and n.target_id == "portal:embedded_s2"
            and n.spec.get("model") == _EXPECTED_EMBEDDED_S2_MODEL
            for n in comp.nodes
        )
        if not has_embedded_s2:
            pack_errors.append(
                "Missing required embedded_s2 node (target_id='portal:embedded_s2', "
                f"spec.model={_EXPECTED_EMBEDDED_S2_MODEL!r})"
            )

        has_branch_router = any(
            n.kind == "branch"
            and n.target_id == "portal:branch"
            and isinstance(n.spec.get("routes"), Mapping)
            and _EXPECTED_TRI_STATE_OUTCOMES.issubset(set(n.spec["routes"].keys()))
            for n in comp.nodes
        )
        if not has_branch_router:
            pack_errors.append(
                "Missing required branch node (target_id='portal:branch', "
                "spec.routes covering act/escalate/hold)"
            )

    return {
        "pack_id": pack_id,
        "path": path_str,
        "valid": len(pack_errors) == 0,
        "content_sha256": declared_sha,
        "computed_sha256": computed_sha,
        "node_count": node_count,
        "topo_order": topo_order,
        "composition_depth": composition_depth,
        "errors": pack_errors,
    }


def validate_portal_pack(
    pack_dict_or_id: str | Mapping[str, Any],
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Validate a single curated or auto-discovered portal pack against Gear-0 invariants."""
    from fractalpus.smartscripts.auto_composer import (
        PORTAL_SCHEMA_VERSION,
        PortalCompositionV1,
        discover_portal_catalog,
        render_smartscript_v2_dag,
        validate_portal_plan,
    )
    from fractalpus.smartscripts.dag import (
        PLAN_SCHEMA_VERSION,
        canonical_json_dumps,
    )

    resolved_root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[3]
    )
    catalog = discover_portal_catalog(resolved_root)

    if isinstance(pack_dict_or_id, str):
        pack_id = pack_dict_or_id.strip()
        path = _pack_path(pack_id)
        pack = load_portal_pack(pack_id)
        if pack is None:
            return {
                "pack_id": pack_id,
                "path": str(path),
                "valid": False,
                "content_sha256": None,
                "computed_sha256": None,
                "node_count": 0,
                "topo_order": [],
                "composition_depth": None,
                "errors": [f"Portal pack not found or invalid JSON: {pack_id}"],
            }
        path_str = str(path)
    elif isinstance(pack_dict_or_id, Mapping):
        comp_raw = pack_dict_or_id.get("composition")
        pack_id = (
            str(comp_raw.get("composition_id", ""))
            if isinstance(comp_raw, Mapping)
            else ""
        )
        pack = pack_dict_or_id
        path_str = "<memory>"
    else:
        return {
            "pack_id": "",
            "path": "<invalid>",
            "valid": False,
            "content_sha256": None,
            "computed_sha256": None,
            "node_count": 0,
            "topo_order": [],
            "composition_depth": None,
            "errors": ["pack_dict_or_id must be a pack_id string or mapping"],
        }

    return _validate_single_portal_pack_dict(
        pack,
        pack_id=pack_id,
        path_str=path_str,
        catalog=catalog,
        PORTAL_SCHEMA_VERSION=PORTAL_SCHEMA_VERSION,
        PLAN_SCHEMA_VERSION=PLAN_SCHEMA_VERSION,
        PortalCompositionV1=PortalCompositionV1,
        canonical_json_dumps=canonical_json_dumps,
        render_smartscript_v2_dag=render_smartscript_v2_dag,
        validate_portal_plan=validate_portal_plan,
    )


def _find_needs_synthesis_true(value: Any, *, path: str = "pack") -> list[str]:
    hits: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            child_path = f"{path}.{key}"
            if key == "needs_synthesis" and item is True:
                hits.append(child_path)
            else:
                hits.extend(_find_needs_synthesis_true(item, path=child_path))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            hits.extend(_find_needs_synthesis_true(item, path=f"{path}[{idx}]"))
    return hits


def validate_curated_portal_packs(
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Validate all curated portal packs against Gear-0 S0 and integrity invariants.

    Lazy-imports ``fractalpus.smartscripts.auto_composer`` and
    ``fractalpus.smartscripts.dag`` so module import remains pure stdlib.
    """
    from fractalpus.smartscripts.auto_composer import (
        PORTAL_SCHEMA_VERSION,
        PortalCompositionV1,
        discover_portal_catalog,
        render_smartscript_v2_dag,
        validate_portal_plan,
    )
    from fractalpus.smartscripts.dag import (
        PLAN_SCHEMA_VERSION,
        canonical_json_dumps,
    )

    resolved_root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[3]
    )
    catalog = discover_portal_catalog(resolved_root)

    packs_report: dict[str, dict[str, Any]] = {}
    all_errors: list[str] = []
    validated_count = 0

    for pack_id in CURATED_PORTAL_PACK_IDS:
        res = _pack_resource(pack_id)
        pack_errors: list[str] = []
        declared_sha: str | None = None
        computed_sha: str | None = None
        node_count = 0
        topo_order: list[str] = []
        composition_depth: int | None = None

        if not res.is_file():
            pack_errors.append(f"Missing curated portal pack file: {res}")
            all_errors.extend(f"[{pack_id}] {err}" for err in pack_errors)
            packs_report[pack_id] = {
                "pack_id": pack_id,
                "path": str(res),
                "valid": False,
                "content_sha256": None,
                "computed_sha256": None,
                "node_count": 0,
                "topo_order": [],
                "composition_depth": None,
                "errors": pack_errors,
            }
            continue

        try:
            pack = json.loads(res.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            res_name = getattr(res, "name", f"{pack_id}.portal.json")
            pack_errors.append(f"Invalid JSON in {res_name}: {exc}")
            all_errors.extend(f"[{pack_id}] {err}" for err in pack_errors)
            packs_report[pack_id] = {
                "pack_id": pack_id,
                "path": str(res),
                "valid": False,
                "content_sha256": None,
                "computed_sha256": None,
                "node_count": 0,
                "topo_order": [],
                "composition_depth": None,
                "errors": pack_errors,
            }
            continue

        if not isinstance(pack, Mapping):
            pack_errors.append("Top-level pack JSON must be an object/mapping")
            all_errors.extend(f"[{pack_id}] {err}" for err in pack_errors)
            packs_report[pack_id] = {
                "pack_id": pack_id,
                "path": str(res),
                "valid": False,
                "content_sha256": None,
                "computed_sha256": None,
                "node_count": 0,
                "topo_order": [],
                "composition_depth": None,
                "errors": pack_errors,
            }
            continue

        # 1. Schema versions
        if pack.get("schema_version") != PORTAL_SCHEMA_VERSION:
            pack_errors.append(
                f"schema_version must be {PORTAL_SCHEMA_VERSION!r}, got {pack.get('schema_version')!r}"
            )
        if pack.get("dag_schema_version") != PLAN_SCHEMA_VERSION:
            pack_errors.append(
                f"dag_schema_version must be {PLAN_SCHEMA_VERSION!r}, got {pack.get('dag_schema_version')!r}"
            )

        # 2. Exact SHA-256 integrity
        raw_sha = pack.get("content_sha256")
        declared_sha = raw_sha if isinstance(raw_sha, str) else None
        body_without_sha = {k: v for k, v in pack.items() if k != "content_sha256"}
        computed_sha = hashlib.sha256(
            canonical_json_dumps(body_without_sha).encode("utf-8")
        ).hexdigest()
        if declared_sha != computed_sha:
            pack_errors.append(
                f"content_sha256 mismatch: declared={declared_sha!r}, computed={computed_sha!r}"
            )

        # 3. Zero needs_synthesis: true anywhere in the pack
        synth_hits = _find_needs_synthesis_true(pack)
        if synth_hits:
            pack_errors.append(
                f"Found disallowed needs_synthesis=true at: {', '.join(synth_hits)}"
            )

        # 4. Lineage invariants
        lineage = pack.get("lineage")
        if not isinstance(lineage, Mapping):
            pack_errors.append("lineage must be an object/mapping")
        else:
            if lineage.get("curated_pack") is not True:
                pack_errors.append("lineage.curated_pack must be true")
            if not isinstance(lineage.get("visited_targets"), (list, tuple)):
                pack_errors.append("lineage.visited_targets must be a list")
            depth_val = lineage.get("composition_depth")
            if not isinstance(depth_val, int) or isinstance(depth_val, bool):
                pack_errors.append("lineage.composition_depth must be an integer")

        # 5. Parse & Gear-0 validate PortalCompositionV1
        comp_raw = pack.get("composition")
        comp: PortalCompositionV1 | None = None
        if not isinstance(comp_raw, Mapping):
            pack_errors.append("composition must be an object/mapping")
        else:
            try:
                comp = PortalCompositionV1.from_dict(comp_raw)
            except Exception as exc:
                pack_errors.append(f"Failed to parse PortalCompositionV1: {exc}")

        if comp is not None:
            node_count = len(comp.nodes)
            if comp.composition_id != pack_id:
                pack_errors.append(
                    f"composition_id mismatch: expected {pack_id!r}, got {comp.composition_id!r}"
                )

            report = validate_portal_plan(comp, catalog=catalog, raise_on_error=False)
            topo_order = list(report.topo_order)
            composition_depth = report.composition_depth
            if not report.valid or report.errors:
                for err in report.errors:
                    pack_errors.append(f"validate_portal_plan: {err}")

            # 6. Render smartscript.v2 DAG & verify schema_version
            embedded_dag = pack.get("smartscript_v2_dag")
            if not isinstance(embedded_dag, Mapping):
                pack_errors.append("smartscript_v2_dag must be an object/mapping")
            elif embedded_dag.get("schema_version") != PLAN_SCHEMA_VERSION:
                pack_errors.append(
                    f"smartscript_v2_dag.schema_version must be {PLAN_SCHEMA_VERSION!r}, "
                    f"got {embedded_dag.get('schema_version')!r}"
                )

            if report.valid:
                try:
                    rendered_dag = render_smartscript_v2_dag(comp, catalog=catalog)
                except Exception as exc:
                    pack_errors.append(f"render_smartscript_v2_dag failed: {exc}")
                else:
                    if rendered_dag.get("schema_version") != PLAN_SCHEMA_VERSION:
                        pack_errors.append(
                            f"Rendered DAG schema_version must be {PLAN_SCHEMA_VERSION!r}, "
                            f"got {rendered_dag.get('schema_version')!r}"
                        )
                    if (
                        isinstance(embedded_dag, Mapping)
                        and rendered_dag.get("schema_version")
                        != embedded_dag.get("schema_version")
                    ):
                        pack_errors.append(
                            "Rendered DAG schema_version does not match pack smartscript_v2_dag"
                        )

            # 7. Required 3-Gear node contracts
            has_blood_call = any(
                n.kind == "call" and n.target_id.startswith("blood:")
                for n in comp.nodes
            )
            if not has_blood_call:
                pack_errors.append(
                    "Missing required S0 call node with target_id starting with 'blood:'"
                )

            has_jev_gate = any(
                n.kind == "jev_s1"
                and n.target_id == "portal:jev_s1"
                and n.spec.get("wire_type") == "choice"
                and isinstance(n.spec.get("outcomes"), (list, tuple))
                and _EXPECTED_TRI_STATE_OUTCOMES.issubset(set(n.spec["outcomes"]))
                for n in comp.nodes
            )
            if not has_jev_gate:
                pack_errors.append(
                    "Missing required jev_s1 node (target_id='portal:jev_s1', "
                    "spec.wire_type='choice', outcomes covering act/escalate/hold)"
                )

            has_embedded_s2 = any(
                n.kind == "embedded_s2"
                and n.target_id == "portal:embedded_s2"
                and n.spec.get("model") == _EXPECTED_EMBEDDED_S2_MODEL
                for n in comp.nodes
            )
            if not has_embedded_s2:
                pack_errors.append(
                    "Missing required embedded_s2 node (target_id='portal:embedded_s2', "
                    f"spec.model={_EXPECTED_EMBEDDED_S2_MODEL!r})"
                )

            has_branch_router = any(
                n.kind == "branch"
                and n.target_id == "portal:branch"
                and isinstance(n.spec.get("routes"), Mapping)
                and _EXPECTED_TRI_STATE_OUTCOMES.issubset(set(n.spec["routes"].keys()))
                for n in comp.nodes
            )
            if not has_branch_router:
                pack_errors.append(
                    "Missing required branch node (target_id='portal:branch', "
                    "spec.routes covering act/escalate/hold)"
                )

        is_valid = len(pack_errors) == 0
        if is_valid:
            validated_count += 1
        else:
            all_errors.extend(f"[{pack_id}] {err}" for err in pack_errors)

        packs_report[pack_id] = {
            "pack_id": pack_id,
            "path": str(res),
            "valid": is_valid,
            "content_sha256": declared_sha,
            "computed_sha256": computed_sha,
            "node_count": node_count,
            "topo_order": topo_order,
            "composition_depth": composition_depth,
            "errors": pack_errors,
        }

    return {
        "valid": len(all_errors) == 0 and validated_count == len(CURATED_PORTAL_PACK_IDS),
        "pack_count": len(CURATED_PORTAL_PACK_IDS),
        "validated_count": validated_count,
        "packs": packs_report,
        "errors": all_errors,
    }


def _extract_inputs(command: str) -> dict[str, str]:
    inputs: dict[str, str] = {"repo_root": "."}
    pr_match = _PR_ARG_RE.search(command)
    if pr_match:
        inputs["pr_number"] = pr_match.group(1)
    tag_match = _TAG_ARG_RE.search(command)
    if tag_match:
        inputs["tag"] = tag_match.group(1)
    cell_match = _CELL_ARG_RE.search(command)
    if cell_match:
        inputs["cell"] = cell_match.group(1)
    return inputs


def _build_match_result(pack_id: str, command: str) -> dict[str, Any]:
    est = _PACK_SAVINGS_ESTIMATES[pack_id]
    return {
        "pack_id": pack_id,
        "advisory_only": True,
        "executes_workflow": False,
        "replacement_command": (
            f"fractalpus compose verify --input "
            f"fractalpus/smartscripts/auto_composer_packs/{pack_id}.portal.json"
        ),
        "inputs": _extract_inputs(command),
        "estimated_usd_saved": float(est["estimated_usd_saved"]),
        "estimated_tokens_saved": int(est["estimated_tokens_saved"]),
        "estimated_ms_saved": int(est["estimated_ms_saved"]),
    }


def match_curated_portal_for_command(command: str) -> dict[str, Any] | None:
    """Fast zero-I/O regex matcher mapping ad-hoc compound shell commands to a curated pack.

    Returns ``None`` for non-strings, empty commands, already-canonical
    ``fractalpus ...`` invocations, and simple single-step everyday commands.
    """
    if not isinstance(command, str):
        return None
    stripped = command.strip()
    if not stripped or _CANONICAL_PREFIX_RE.match(stripped):
        return None

    is_compound = bool(_COMPOUND_OP_RE.search(stripped))
    has_perturbation = bool(_PERTURBATION_RE.search(stripped))
    has_jev = bool(_JEV_RE.search(stripped))
    has_audit_cal = bool(_AUDIT_CALIBRATE_RE.search(stripped))
    has_det_collapse = bool(_DETERMINISM_COLLAPSE_RE.search(stripped))
    has_det_action = bool(_DET_AUDIT_ACTION_RE.search(stripped))
    has_strangler = bool(_STRANGLER_RE.search(stripped))

    # Allow explicit portal-scoped single commands only when multiple domain tokens co-occur;
    # require a compound shell chain for all general multi-step tool combinations.
    explicit_portal_scoped = (
        (has_perturbation and has_jev)
        or (has_det_collapse and has_det_action)
        or (has_strangler and bool(_VERIFY_CHECK_RE.search(stripped)))
    )
    if not is_compound and not explicit_portal_scoped:
        return None

    has_pytest = bool(_PYTEST_RE.search(stripped))
    has_wiring = bool(_CHECK_WIRING_RE.search(stripped))

    # 1. determinism-collapse-audit
    if has_det_collapse and has_det_action:
        return _build_match_result("determinism-collapse-audit", stripped)

    # 2. perturbation-jev-audit
    if (
        (has_perturbation and has_jev)
        or (has_jev and has_audit_cal)
        or (bool(_MUTATION_RE.search(stripped)) and (has_pytest or has_audit_cal))
    ):
        return _build_match_result("perturbation-jev-audit", stripped)

    # 2. strangler-cell-verify
    if (
        (has_strangler and (has_pytest or bool(_VERIFY_CHECK_RE.search(stripped))))
        or (has_wiring and bool(_CELL_RE.search(stripped)))
        or (bool(_GOD_FILE_OR_ARCH_RE.search(stripped)) and has_pytest)
    ):
        return _build_match_result("strangler-cell-verify", stripped)

    # 3. release-activation-parity
    has_wheel = bool(_WHEEL_RE.search(stripped))
    if (
        (bool(_PIP_INSTALL_RE.search(stripped)) and (has_wheel or bool(_EMPTY_PYTHONPATH_RE.search(stripped))))
        or (bool(_GIT_TAG_RE.search(stripped)) and (has_pytest or has_wheel or bool(_RELEASE_RE.search(stripped))))
        or (bool(_PYPROJECT_RE.search(stripped)) and (has_pytest or has_wheel))
        or (bool(_BUILD_RE.search(stripped)) and (bool(_TWINE_RE.search(stripped)) or has_wheel or bool(_PARITY_RE.search(stripped))))
    ):
        return _build_match_result("release-activation-parity", stripped)

    # 4. pre-pr-full-gate
    if (
        (bool(_RUFF_RE.search(stripped)) and has_pytest)
        or (has_pytest and bool(_GH_PR_CREATE_RE.search(stripped)))
        or (has_wiring and has_pytest)
        or (bool(_ANTI_THEATER_RE.search(stripped)) and has_pytest)
    ):
        return _build_match_result("pre-pr-full-gate", stripped)

    return None


__all__ = [
    "CURATED_PORTAL_PACK_IDS",
    "discover_all_portal_pack_ids",
    "get_curated_portal_pack",
    "list_curated_portal_packs",
    "load_portal_pack",
    "match_curated_portal_for_command",
    "validate_curated_portal_packs",
    "validate_portal_pack",
]
