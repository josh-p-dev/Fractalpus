"""Dynamic Universal Capability Census for Fractalpus.

Discovers every Python module under ``fractalpus/**/*.py`` and every Rust crate
under ``fractalpus-native/**/Cargo.toml`` without hardcoded organ lists, computes
AST import/call-graph reachability from live entrypoint roots, joins ledger
events from ``capability_ledger.jsonl``, and classifies every organ on the
Honesty Ladder:

- ``EFFECTIVE_LIVE``: observed ``effective`` events > 0
- ``INVOKED_ONLY``: observed ``invoked``/``executed`` events > 0, ``effective`` == 0
- ``WIRED_IDLE``: zero invocations, reachable from at least one live entrypoint
- ``UNWIRED``: zero invocations, not reachable from any live entrypoint
"""

from __future__ import annotations

import ast
from collections import defaultdict, deque
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

ORGAN_STATUSES: tuple[str, ...] = (
    "EFFECTIVE_LIVE",
    "INVOKED_ONLY",
    "WIRED_IDLE",
    "UNWIRED",
)

SCHEMA_VERSION = "1.0"

_PACKAGE_SECTION_RE = re.compile(r"^\s*\[package\]\s*(?:#.*)?$", re.MULTILINE)
_NEXT_SECTION_RE = re.compile(r"^\s*\[[^\]]+\]\s*(?:#.*)?$", re.MULTILINE)
_TOML_NAME_RE = re.compile(r'^\s*name\s*=\s*(["\'])([^"\']+)\1\s*(?:#.*)?$', re.MULTILINE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _path_to_module_id(rel_path: str) -> str:
    """Convert a POSIX relative ``.py`` path to a dotted module name."""
    parts = list(Path(rel_path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _module_package(rel_path: str, module_id: str) -> str:
    """Return the package name for a module path (for resolving relative imports)."""
    if rel_path.endswith("/__init__.py") or rel_path == "__init__.py":
        return module_id
    if "." in module_id:
        return module_id.rsplit(".", 1)[0]
    return ""


def _parse_cargo_package_name(cargo_path: Path) -> str | None:
    """Extract ``[package].name`` from a ``Cargo.toml`` file, or None if workspace-only."""
    try:
        raw_text = cargo_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None

    if tomllib is not None:
        try:
            data = tomllib.loads(raw_text)
        except Exception:
            data = None
        if isinstance(data, dict):
            pkg = data.get("package")
            if isinstance(pkg, dict):
                name = pkg.get("name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
            return None

    # Pure-stdlib regex fallback for Python 3.10 (or malformed TOML).
    pkg_match = _PACKAGE_SECTION_RE.search(raw_text)
    if not pkg_match:
        return None
    section_start = pkg_match.end()
    next_match = _NEXT_SECTION_RE.search(raw_text, section_start)
    section_body = raw_text[section_start : next_match.start() if next_match else len(raw_text)]
    name_match = _TOML_NAME_RE.search(section_body)
    if not name_match:
        return None
    name = name_match.group(2).strip()
    return name or None


def _discover_python_organs(repo_root: Path) -> list[dict[str, str]]:
    """Discover all Python modules under ``fractalpus/**/*.py``."""
    pkg_root = repo_root / "fractalpus"
    if not pkg_root.is_dir():
        return []

    organs: list[dict[str, str]] = []
    for py_file in sorted(pkg_root.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        rel_path = py_file.relative_to(repo_root).as_posix()
        module_id = _path_to_module_id(rel_path)
        if not module_id:
            continue
        organs.append(
            {
                "organ_id": module_id,
                "kind": "python_module",
                "rel_path": rel_path,
                "stem": py_file.stem if py_file.stem != "__init__" else py_file.parent.name,
            }
        )
    return organs


def _discover_native_crates(repo_root: Path) -> list[dict[str, str]]:
    """Discover all Rust crates under ``fractalpus-native/**/Cargo.toml`` and ``crates/**/Cargo.toml``."""
    crates: list[dict[str, str]] = []
    seen_paths: set[Path] = set()
    for base_name in ("fractalpus-native", "crates"):
        native_root = repo_root / base_name
        if not native_root.is_dir():
            continue
        for cargo_file in sorted(native_root.rglob("Cargo.toml")):
            if "target" in cargo_file.parts:
                continue
            resolved = cargo_file.resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            crate_name = _parse_cargo_package_name(cargo_file)
            if not crate_name:
                continue
            rel_path = cargo_file.relative_to(repo_root).as_posix()
            crates.append(
                {
                    "organ_id": f"native.{crate_name}",
                    "kind": "native_crate",
                    "rel_path": rel_path,
                    "stem": crate_name,
                }
            )
    return crates


def _is_entrypoint_root(rel_path: str) -> bool:
    """Return True if ``rel_path`` is a live entrypoint root."""
    if rel_path.startswith("hooks/") and rel_path.endswith(".py"):
        return True
    prefix_roots = (
        "fractalpus/bus/",
        "fractalpus/mcp_server/",
        "fractalpus/commands/",
        "fractalpus/smartscripts/",
        "fractalpus/octopus_ledger/",
    )
    if any(rel_path.startswith(prefix) for prefix in prefix_roots):
        return True
    if rel_path == "fractalpus/__main__.py":
        return True
    if rel_path.startswith("fractalpus/") and rel_path.count("/") == 1:
        filename = rel_path.split("/", 1)[1]
        if (
            filename.startswith("cli")
            or filename.startswith("autopilot")
            or filename.startswith("init")
            or filename.startswith("octopus_")
        ):
            return True
    return False


def _resolve_relative_import(package: str, level: int, module: str | None) -> str | None:
    """Resolve a relative ``from ... import ...`` base module name."""
    pkg_parts = package.split(".") if package else []
    up = level - 1
    if up > len(pkg_parts):
        return None
    base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
    if module:
        base_parts = base_parts + module.split(".")
    resolved = ".".join(part for part in base_parts if part)
    return resolved or None


def _extract_dynamic_import_literal(node: ast.Call) -> str | None:
    """Extract string literal from ``importlib.import_module("...")`` or ``__import__("...")``."""
    func = node.func
    is_dynamic = False
    if isinstance(func, ast.Name) and func.id == "__import__":
        is_dynamic = True
    elif isinstance(func, ast.Attribute) and func.attr == "import_module":
        is_dynamic = True
    if not is_dynamic or not node.args:
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        target = first.value.strip()
        if target.startswith("fractalpus"):
            return target
    return None


def _extract_import_edges(
    tree: ast.AST,
    *,
    package: str,
    known_modules: set[str],
) -> set[str]:
    """Extract internal ``fractalpus`` import targets from a parsed Python AST."""
    edges: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                if name in known_modules:
                    edges.add(name)
                elif name.startswith("fractalpus."):
                    # Also check parent packages if a submodule import wasn't exact.
                    parts = name.split(".")
                    for idx in range(len(parts) - 1, 0, -1):
                        candidate = ".".join(parts[:idx])
                        if candidate in known_modules:
                            edges.add(candidate)
                            break
        elif isinstance(node, ast.ImportFrom):
            base: str | None
            if node.level > 0:
                base = _resolve_relative_import(package, node.level, node.module)
            else:
                base = node.module

            if not base:
                continue
            if base in known_modules:
                edges.add(base)
            for alias in node.names:
                if alias.name == "*":
                    continue
                sub = f"{base}.{alias.name}"
                if sub in known_modules:
                    edges.add(sub)
        elif isinstance(node, ast.Call):
            dyn_target = _extract_dynamic_import_literal(node)
            if not dyn_target:
                continue
            if dyn_target in known_modules:
                edges.add(dyn_target)
            else:
                parts = dyn_target.split(".")
                for idx in range(len(parts) - 1, 0, -1):
                    candidate = ".".join(parts[:idx])
                    if candidate in known_modules:
                        edges.add(candidate)
                        break

    return edges


def _build_import_graph(
    repo_root: Path,
    known_py_organs: set[str],
) -> tuple[dict[str, set[str]], set[str], dict[str, str]]:
    """Parse Python files under ``fractalpus/``, ``hooks/``, and ``scripts/``."""
    graph: dict[str, set[str]] = defaultdict(set)
    entrypoint_roots: set[str] = set()
    sources: dict[str, str] = {}

    scan_dirs = (repo_root / "fractalpus", repo_root / "hooks", repo_root / "scripts")
    all_nodes = set(known_py_organs)

    parsed_files: list[tuple[str, str, ast.AST]] = []
    for scan_dir in scan_dirs:
        if not scan_dir.is_dir():
            continue
        for py_file in sorted(scan_dir.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            rel_path = py_file.relative_to(repo_root).as_posix()
            module_id = _path_to_module_id(rel_path)
            if not module_id:
                continue
            try:
                source_text = py_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            sources[module_id] = source_text
            all_nodes.add(module_id)
            if _is_entrypoint_root(rel_path):
                entrypoint_roots.add(module_id)
            try:
                tree = ast.parse(source_text, filename=rel_path)
            except SyntaxError:
                continue
            parsed_files.append((rel_path, module_id, tree))

    for rel_path, module_id, tree in parsed_files:
        package = _module_package(rel_path, module_id)
        targets = _extract_import_edges(tree, package=package, known_modules=all_nodes)
        targets.discard(module_id)
        if targets:
            graph[module_id].update(targets)

    return graph, entrypoint_roots, sources


def _compute_reachability(
    graph: dict[str, set[str]],
    entrypoint_roots: set[str],
) -> dict[str, list[str]]:
    """Compute sorted entrypoint root IDs that can reach each module via BFS."""
    reachable_by_node: dict[str, set[str]] = defaultdict(set)

    for root in sorted(entrypoint_roots):
        visited: set[str] = {root}
        queue: deque[str] = deque([root])
        while queue:
            current = queue.popleft()
            reachable_by_node[current].add(root)
            for neighbor in graph.get(current, ()):
                if neighbor not in visited:
                    visited.add(neighbor)
                    queue.append(neighbor)

    return {node: sorted(roots) for node, roots in reachable_by_node.items()}


def _build_native_reference_corpus(
    repo_root: Path,
    reachable_modules: set[str],
    sources: dict[str, str],
) -> dict[str, str]:
    """Collect text corpus used to detect native crate wiring references."""
    corpus: dict[str, str] = {}

    for module_id in sorted(reachable_modules):
        text = sources.get(module_id)
        if text:
            corpus[module_id] = text

    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            corpus["pyproject.toml"] = pyproject.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            pass

    scripts_dir = repo_root / "scripts"
    if scripts_dir.is_dir():
        for script_file in sorted(scripts_dir.rglob("*")):
            if not script_file.is_file() or "__pycache__" in script_file.parts:
                continue
            rel_path = script_file.relative_to(repo_root).as_posix()
            if rel_path.endswith(".py"):
                mod_id = _path_to_module_id(rel_path)
                if mod_id in corpus:
                    continue
            try:
                corpus[rel_path] = script_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue

    return corpus


def _find_crate_references(crate_name: str, corpus: dict[str, str]) -> list[str]:
    """Return sorted source IDs/rel_paths referencing ``crate_name`` (exact, -, or _)."""
    variants = {
        crate_name,
        crate_name.replace("-", "_"),
        crate_name.replace("_", "-"),
    }
    pattern = re.compile(
        r"(?<![A-Za-z0-9_-])(?:"
        + "|".join(re.escape(v) for v in sorted(variants, key=len, reverse=True))
        + r")(?![A-Za-z0-9_-])"
    )
    refs: list[str] = []
    for source_id, text in corpus.items():
        if pattern.search(text):
            refs.append(source_id)
    return sorted(refs)


def _read_jsonl_fallback(ledger_path: Path) -> list[dict[str, Any]]:
    """Self-contained fail-open JSONL ledger reader."""
    if not ledger_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    try:
        raw_lines = ledger_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def _load_ledger_events(ledger_path: Path) -> list[dict[str, Any]]:
    """Read ledger events via ``emitter.read_ledger_events`` when available, else fallback."""
    if not ledger_path.is_file():
        return []
    try:
        from fractalpus.octopus_ledger.emitter import read_ledger_events  # type: ignore[import-not-found]

        loaded = read_ledger_events(ledger_path=ledger_path)
        if isinstance(loaded, list):
            return [ev for ev in loaded if isinstance(ev, dict)]
    except Exception:
        pass
    return _read_jsonl_fallback(ledger_path)


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _extract_metric(event: dict[str, Any], detail: dict[str, Any], key: str) -> float | None:
    val = _coerce_float(event.get(key))
    if val is not None:
        return val
    return _coerce_float(detail.get(key))


def _normalize_hyphen_underscore(name: str) -> str:
    return name.lower().replace("-", "_")


def _build_organ_matcher(
    organs: list[dict[str, str]],
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Build exact, unambiguous stem, and normalized hyphen/underscore lookup maps."""
    exact_map: dict[str, str] = {}
    stem_candidates: dict[str, list[str]] = defaultdict(list)
    norm_candidates: dict[str, list[str]] = defaultdict(list)

    for organ in organs:
        organ_id = organ["organ_id"]
        stem = organ["stem"]
        exact_map[organ_id] = organ_id
        exact_map[organ_id.lower()] = organ_id

        stem_candidates[stem].append(organ_id)
        stem_candidates[stem.lower()].append(organ_id)

        norm_candidates[_normalize_hyphen_underscore(organ_id)].append(organ_id)
        norm_candidates[_normalize_hyphen_underscore(stem)].append(organ_id)

    unambiguous_stem = {
        key: vals[0] for key, vals in stem_candidates.items() if len(set(vals)) == 1
    }
    unambiguous_norm = {
        key: vals[0] for key, vals in norm_candidates.items() if len(set(vals)) == 1
    }
    return exact_map, unambiguous_stem, unambiguous_norm


def _match_event_to_organ(
    event_id: str,
    exact_map: dict[str, str],
    stem_map: dict[str, str],
    norm_map: dict[str, str],
) -> str | None:
    """Match a ledger event ID to a discovered ``organ_id``."""
    if event_id in exact_map:
        return exact_map[event_id]
    lower = event_id.lower()
    if lower in exact_map:
        return exact_map[lower]
    if event_id in stem_map:
        return stem_map[event_id]
    if lower in stem_map:
        return stem_map[lower]
    norm = _normalize_hyphen_underscore(event_id)
    if norm in norm_map:
        return norm_map[norm]
    return None


def _new_stats_bucket() -> dict[str, Any]:
    return {
        "available": 0,
        "enabled": 0,
        "invoked": 0,
        "effective": 0,
        "latency_ms_sum": 0.0,
        "latency_ms_count": 0,
        "tokens_saved_est": 0,
        "cost_usd_saved": 0.0,
        "last_ts_utc": None,
    }


def _record_event_into_bucket(
    bucket: dict[str, Any],
    event: dict[str, Any],
    state: str,
    ts_utc: str | None,
) -> None:
    if state == "available":
        bucket["available"] += 1
    elif state == "enabled":
        bucket["enabled"] += 1
    elif state in ("invoked", "executed"):
        bucket["invoked"] += 1
    elif state == "effective":
        bucket["effective"] += 1

    detail = event.get("detail")
    detail_dict = detail if isinstance(detail, dict) else {}

    latency = _extract_metric(event, detail_dict, "latency_ms")
    if latency is not None:
        bucket["latency_ms_sum"] += latency
        bucket["latency_ms_count"] += 1

    tokens_saved = _extract_metric(event, detail_dict, "tokens_saved_est")
    if tokens_saved is not None:
        bucket["tokens_saved_est"] += int(tokens_saved)

    cost_saved = _extract_metric(event, detail_dict, "cost_usd_saved")
    if cost_saved is not None:
        bucket["cost_usd_saved"] += cost_saved

    if ts_utc:
        prev = bucket["last_ts_utc"]
        if prev is None or ts_utc > prev:
            bucket["last_ts_utc"] = ts_utc


def _classify_organ(invoked: int, effective: int, wired: bool) -> str:
    if effective > 0:
        return "EFFECTIVE_LIVE"
    if invoked > 0:
        return "INVOKED_ONLY"
    if wired:
        return "WIRED_IDLE"
    return "UNWIRED"


def _recommended_action(status: str) -> str:
    if status == "UNWIRED":
        return "wire_or_prune"
    if status == "WIRED_IDLE":
        return "verify_invocation_or_prune"
    return "monitor"


def format_census_digest(report: dict[str, Any], *, max_len: int = 200) -> str:
    """Format a compact single-line census digest strictly within ``max_len`` chars."""
    if max_len <= 0:
        return ""
    counts = report.get("counts", {}) if isinstance(report, dict) else {}
    total = int(counts.get("total", 0))
    eff = int(counts.get("effective_live", 0))
    inv = int(counts.get("invoked_only", 0))
    wired = int(counts.get("wired_idle", 0))
    unwired = int(counts.get("unwired", 0))

    ledger = report.get("ledger_summary", {}) if isinstance(report, dict) else {}
    tokens_saved = int(ledger.get("tokens_saved_est", 0))
    cost_saved = float(ledger.get("cost_usd_saved", 0.0))

    candidates = [
        (
            f"CENSUS {total} organs | EFFECTIVE_LIVE={eff} INVOKED_ONLY={inv} "
            f"WIRED_IDLE={wired} UNWIRED={unwired} | saved={tokens_saved}tok ${cost_saved:.2f}"
        ),
        (
            f"CENSUS {total} | EFF={eff} INV={inv} WIRED={wired} UNW={unwired} "
            f"| {tokens_saved}tok ${cost_saved:.2f}"
        ),
        f"CENSUS {total}: EFF={eff} INV={inv} W={wired} U={unwired}",
        f"{total}: E{eff}/I{inv}/W{wired}/U{unwired}",
    ]

    for candidate in candidates:
        single = " ".join(candidate.replace("\r", " ").replace("\n", " ").split())
        if len(single) <= max_len:
            return single

    fallback = " ".join(candidates[-1].replace("\r", " ").replace("\n", " ").split())
    if max_len <= 3:
        return fallback[:max_len]
    return fallback[: max_len - 3] + "..."


def run_organ_census(
    repo_root: str | Path | None = None,
    *,
    ops_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    autophagy_min_waves: int = 3,
    top_n: int = 10,
    status_filter: str | None = None,
) -> dict[str, Any]:
    """Run a dynamic capability census across Python modules and Rust native crates."""
    root = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[2]
    resolved_ledger = (
        Path(ledger_path)
        if ledger_path is not None
        else (Path(ops_dir) if ops_dir is not None else root / ".ops") / "capability_ledger.jsonl"
    )

    py_organs = _discover_python_organs(root)
    native_crates = _discover_native_crates(root)
    all_discovered = py_organs + native_crates
    known_py_ids = {item["organ_id"] for item in py_organs}

    graph, entrypoint_roots, sources = _build_import_graph(root, known_py_ids)
    reachability = _compute_reachability(graph, entrypoint_roots)
    reachable_py_modules = set(reachability.keys())
    native_corpus = _build_native_reference_corpus(root, reachable_py_modules, sources)

    exact_map, stem_map, norm_map = _build_organ_matcher(all_discovered)
    organ_stats: dict[str, dict[str, Any]] = {
        item["organ_id"]: _new_stats_bucket() for item in all_discovered
    }
    ledger_only_stats: dict[str, dict[str, Any]] = {}

    events = _load_ledger_events(resolved_ledger)
    ledger_total_events = 0
    ledger_effective_events = 0
    ledger_invoked_events = 0
    ledger_tokens_saved = 0
    ledger_cost_saved = 0.0

    for event in events:
        raw_id = event.get("organ_id") or event.get("capability_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        event_id = raw_id.strip()
        raw_state = event.get("state") or event.get("event_type")
        state = raw_state.strip().lower() if isinstance(raw_state, str) else ""
        raw_ts = event.get("ts_utc") or event.get("timestamp_utc")
        ts_utc = raw_ts.strip() if isinstance(raw_ts, str) and raw_ts.strip() else None

        ledger_total_events += 1
        if state == "effective":
            ledger_effective_events += 1
        elif state in ("invoked", "executed"):
            ledger_invoked_events += 1

        detail = event.get("detail")
        detail_dict = detail if isinstance(detail, dict) else {}
        tok = _extract_metric(event, detail_dict, "tokens_saved_est")
        if tok is not None:
            ledger_tokens_saved += int(tok)
        cost = _extract_metric(event, detail_dict, "cost_usd_saved")
        if cost is not None:
            ledger_cost_saved += cost

        matched_organ_id = _match_event_to_organ(event_id, exact_map, stem_map, norm_map)
        if matched_organ_id is not None:
            _record_event_into_bucket(organ_stats[matched_organ_id], event, state, ts_utc)
        else:
            bucket = ledger_only_stats.setdefault(event_id, _new_stats_bucket())
            _record_event_into_bucket(bucket, event, state, ts_utc)

    organ_rows: list[dict[str, Any]] = []
    status_counts = {status: 0 for status in ORGAN_STATUSES}

    for item in all_discovered:
        organ_id = item["organ_id"]
        kind = item["kind"]
        rel_path = item["rel_path"]
        stats = organ_stats[organ_id]

        if kind == "python_module":
            reachable_from = reachability.get(organ_id, [])
            wired = bool(reachable_from)
        else:
            reachable_from = _find_crate_references(item["stem"], native_corpus)
            wired = bool(reachable_from)

        invoked = int(stats["invoked"])
        effective = int(stats["effective"])
        status = _classify_organ(invoked, effective, wired)
        status_counts[status] += 1

        latency_count = int(stats["latency_ms_count"])
        avg_latency: float | None = (
            round(stats["latency_ms_sum"] / latency_count, 3) if latency_count > 0 else None
        )

        organ_rows.append(
            {
                "organ_id": organ_id,
                "kind": kind,
                "rel_path": rel_path,
                "status": status,
                "wired": wired,
                "reachable_from": reachable_from,
                "available": int(stats["available"]),
                "enabled": int(stats["enabled"]),
                "invoked": invoked,
                "effective": effective,
                "latency_ms": avg_latency,
                "tokens_saved_est": int(stats["tokens_saved_est"]),
                "cost_usd_saved": round(float(stats["cost_usd_saved"]), 6),
                "last_ts_utc": stats["last_ts_utc"],
            }
        )

    counts = {
        "total": len(organ_rows),
        "effective_live": status_counts["EFFECTIVE_LIVE"],
        "invoked_only": status_counts["INVOKED_ONLY"],
        "wired_idle": status_counts["WIRED_IDLE"],
        "unwired": status_counts["UNWIRED"],
        "python_organs": len(py_organs),
        "native_crates": len(native_crates),
    }

    top_roi_organs = sorted(
        organ_rows,
        key=lambda row: (
            row["cost_usd_saved"],
            row["tokens_saved_est"],
            row["effective"],
            row["invoked"],
        ),
        reverse=True,
    )[: max(0, top_n)]

    autophagy_candidates = [
        {
            "organ_id": row["organ_id"],
            "kind": row["kind"],
            "rel_path": row["rel_path"],
            "status": row["status"],
            "autophagy_min_waves": autophagy_min_waves,
            "recommended_action": _recommended_action(row["status"]),
        }
        for row in organ_rows
        if row["invoked"] == 0 and row["effective"] == 0
    ]

    ledger_only_capabilities = [
        {
            "capability_id": cap_id,
            "available": int(stats["available"]),
            "enabled": int(stats["enabled"]),
            "invoked": int(stats["invoked"]),
            "effective": int(stats["effective"]),
            "tokens_saved_est": int(stats["tokens_saved_est"]),
            "cost_usd_saved": round(float(stats["cost_usd_saved"]), 6),
            "last_ts_utc": stats["last_ts_utc"],
        }
        for cap_id, stats in sorted(ledger_only_stats.items())
    ]

    filtered_organs = organ_rows
    if status_filter is not None and status_filter.strip():
        target_status = status_filter.strip().upper()
        filtered_organs = [row for row in organ_rows if row["status"] == target_status]

    ledger_summary = {
        "total_events": ledger_total_events,
        "effective_events": ledger_effective_events,
        "invoked_events": ledger_invoked_events,
        "tokens_saved_est": ledger_tokens_saved,
        "cost_usd_saved": round(ledger_cost_saved, 6),
    }

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": _utc_now_iso(),
        "counts": counts,
        "digest_banner": "",
        "top_roi_organs": top_roi_organs,
        "autophagy_candidates": autophagy_candidates,
        "organs": filtered_organs,
        "ledger_only_capabilities": ledger_only_capabilities,
        "ledger_summary": ledger_summary,
    }
    report["digest_banner"] = format_census_digest(report, max_len=200)
    return report
