"""Self-registering CLI command cell: ``fractalpus catalog``.

Sterile Import Gate: all internal library imports are kept lazy inside handlers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_CATALOG_CACHE_SCHEMA_VERSION = "1.0"
_DEFAULT_CATALOG_CACHE_REL = Path(".ops") / "cache" / "smartscript_catalog_cache.json"


def _default_catalog_cache_path() -> Path:
    override = os.environ.get("FRACTALPUS_CATALOG_CACHE_PATH", "").strip()
    if override:
        return Path(override)
    return _DEFAULT_CATALOG_CACHE_REL


def _sha384_digest(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha384(canonical.encode("utf-8")).hexdigest()


def load_catalog_cache(
    expected_digest: str,
    *,
    cache_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Load a SHA-384-keyed catalog summary from disk, failing open to ``None``."""
    path = Path(cache_path) if cache_path is not None else _default_catalog_cache_path()
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema_version") != _CATALOG_CACHE_SCHEMA_VERSION:
        return None
    if data.get("digest") != expected_digest:
        return None
    summary = data.get("summary")
    if not isinstance(summary, dict):
        return None
    return summary


def save_catalog_cache(
    digest: str,
    summary: dict[str, Any],
    *,
    cache_path: Path | str | None = None,
) -> bool:
    """Persist a SHA-384-keyed catalog summary to disk, failing open on I/O errors."""
    path = Path(cache_path) if cache_path is not None else _default_catalog_cache_path()
    payload = {
        "schema_version": _CATALOG_CACHE_SCHEMA_VERSION,
        "digest": digest,
        "summary": summary,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8")
    except OSError:
        return False
    return True


_GEAR_LABELS: dict[str, str] = {
    "S0": "native Blood",
    "S1": "Jev",
    "S2": "LLM",
}


def _extract_pack_gears(pack: dict[str, Any]) -> list[str]:
    """Return sorted unique gears (S0/S1/S2) declared by a catalog pack."""
    found: set[str] = set()
    raw_gears = pack.get("gears")
    if isinstance(raw_gears, list):
        for item in raw_gears:
            tok = str(item).strip().upper()
            if tok.startswith("S0") or "BLOOD" in tok:
                found.add("S0")
            elif tok.startswith("S1") or "JEV" in tok:
                found.add("S1")
            elif tok.startswith("S2") or "LLM" in tok:
                found.add("S2")
    cost_tier = str(pack.get("cost_tier") or pack.get("tier") or "").strip().upper()
    if cost_tier:
        if "S0" in cost_tier or "BLOOD" in cost_tier or "DETERMINISTIC" in cost_tier:
            found.add("S0")
        if "S1" in cost_tier or "JEV" in cost_tier:
            found.add("S1")
        if "S2" in cost_tier or "LLM" in cost_tier or "MODEL" in cost_tier:
            found.add("S2")
    for list_key in ("stages", "steps", "nodes"):
        items = pack.get(list_key)
        if isinstance(items, list):
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                g = str(entry.get("gear") or entry.get("tier") or entry.get("cost_tier") or "").upper()
                if g.startswith("S2") or "LLM" in g:
                    found.add("S2")
                elif g.startswith("S1") or "JEV" in g:
                    found.add("S1")
                elif g.startswith("S0") or "BLOOD" in g:
                    found.add("S0")
    if not found:
        found.add("S0")
    return [g for g in ("S0", "S1", "S2") if g in found]


def summarize_pack_gears(packs: Sequence[dict[str, Any]]) -> dict[str, int]:
    """Count packs by gear composition (S0 native Blood / S1 Jev / S2 LLM)."""
    counts = {"S0": 0, "S1": 0, "S2": 0}
    for pack in packs:
        if not isinstance(pack, dict):
            continue
        for gear in _extract_pack_gears(pack):
            counts[gear] += 1
    return counts


def _format_gear_summary(counts: dict[str, int]) -> str:
    return (
        f"Gears: S0={counts.get('S0', 0)} ({_GEAR_LABELS['S0']}) | "
        f"S1={counts.get('S1', 0)} ({_GEAR_LABELS['S1']}) | "
        f"S2={counts.get('S2', 0)} ({_GEAR_LABELS['S2']})"
    )


def _default_catalog_summary(packs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    return {
        "count": len(packs),
        "pack_ids": sorted(str(p.get("id", "")) for p in packs if p.get("id")),
        "categories": sorted({str(p.get("category", "")) for p in packs if p.get("category")}),
        "gear_counts": summarize_pack_gears(packs),
    }


def summarize_catalog_cached(
    packs: Sequence[dict[str, Any]],
    *,
    compute_fn: Callable[[Sequence[dict[str, Any]]], dict[str, Any]] | None = None,
    cache_path: Path | str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return ``(summary, cache_hit)`` using SHA-384 content-addressed caching."""
    digest = _sha384_digest(packs)
    cached = load_catalog_cache(digest, cache_path=cache_path)
    if cached is not None:
        return cached, True
    builder = compute_fn if compute_fn is not None else _default_catalog_summary
    summary = builder(packs)
    save_catalog_cache(digest, summary, cache_path=cache_path)
    return summary, False


def _format_explain_steps(title: str, steps: Sequence[str]) -> str:
    lines = [f"Explain: {title}"]
    for idx, step in enumerate(steps, start=1):
        lines.append(f"  {idx}. {step}")
    return "\n".join(lines)


def _parse_typed_value(raw: str) -> Any:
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


def _parse_inputs(pairs: Sequence[str] | None, input_json: str | None) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    if input_json:
        parsed = json.loads(input_json)
        if not isinstance(parsed, dict):
            raise ValueError("--input-json must decode to a JSON object")
        merged.update(parsed)
    for item in pairs or ():
        if "=" not in item:
            raise ValueError(f"Invalid --input {item!r}: expected key=value")
        key, val = item.split("=", 1)
        if not key.strip():
            raise ValueError(f"Invalid --input {item!r}: key cannot be empty")
        merged[key.strip()] = _parse_typed_value(val)
    return merged


def _emit(payload: Any, *, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(text)


def _cmd_list(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts.library import discover_library_packs

    category = getattr(args, "category", None)
    tag = getattr(args, "tag", None)
    as_json = bool(getattr(args, "json", False))
    packs = discover_library_packs(category=category, tag=tag)
    if bool(getattr(args, "explain", False)) and not as_json:
        summary, cache_hit = summarize_catalog_cached(packs)
        text = _format_explain_steps(
            "fractalpus catalog list",
            [
                f"Filters: category={category or 'any'}, tag={tag or 'any'}",
                f"Lookup source: catalog summary cache ({'hit' if cache_hit else 'miss'}, sha384)",
                f"Matched {summary.get('count', len(packs))} pack(s) across {len(summary.get('categories', []))} category/ies",
                "Emit pack ID, category, cost tier, and description",
            ],
        )
        print(text)
        return 0
    gear_counts = summarize_pack_gears(packs)
    lines = [
        f"{p['id']} [{p['category']}] ({p['cost_tier']}) - {p['description']}"
        for p in packs
    ]
    if lines:
        text = "\n".join([*lines, _format_gear_summary(gear_counts)])
    else:
        text = "No SmartScript packs found."
    _emit(
        {"ok": True, "count": len(packs), "gear_summary": gear_counts, "packs": packs},
        as_json=as_json,
        text=text,
    )
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts.library import discover_library_packs

    packs = discover_library_packs(query=args.query)
    if bool(getattr(args, "explain", False)) and not bool(args.json):
        summary, cache_hit = summarize_catalog_cached(packs)
        text = _format_explain_steps(
            "fractalpus catalog search",
            [
                f"Query: {args.query!r} (case-insensitive substring match)",
                f"Lookup source: catalog summary cache ({'hit' if cache_hit else 'miss'}, sha384)",
                f"Matched {summary.get('count', len(packs))} pack(s)",
                "Emit matching pack IDs, categories, and descriptions",
            ],
        )
        print(text)
        return 0
    lines = [
        f"{p['id']} [{p['category']}] - {p['description']}"
        for p in packs
    ]
    text = "\n".join(lines) if lines else f"No SmartScript packs matching {args.query!r}."
    _emit(
        {"ok": True, "query": args.query, "count": len(packs), "packs": packs},
        as_json=bool(args.json),
        text=text,
    )
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts.library import inspect_library_pack

    if bool(getattr(args, "explain", False)) and not bool(args.json):
        text = _format_explain_steps(
            f"fractalpus catalog inspect {args.pack_id}",
            [
                f"Resolve pack ID {args.pack_id!r} in the SmartScript library registry",
                "Verify entrypoint availability and construct example CLI invocation",
                "Emit pack metadata (id, name, category, description, entrypoint)",
            ],
        )
        print(text)
        return 0
    try:
        spec = inspect_library_pack(args.pack_id)
    except KeyError as exc:
        err = {"ok": False, "error": str(exc)}
        _emit(err, as_json=bool(args.json), text=f"error: {exc}")
        return 1
    gears = _extract_pack_gears(spec)
    gear_text = ", ".join(f"{g} ({_GEAR_LABELS[g]})" for g in gears)
    text = (
        f"{spec['id']} ({spec['name']}) [{spec['category']}]\n"
        f"Description: {spec['description']}\n"
        f"Gears: {gear_text}\n"
        f"Entrypoint: {spec.get('entrypoint') or 'none'} (callable={spec['callable_available']})\n"
        f"Example: {spec['example_cli']}"
    )
    _emit({"ok": True, "gears": gears, "pack": spec}, as_json=bool(args.json), text=text)
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    if bool(getattr(args, "explain", False)) and not bool(args.json):
        try:
            inputs = _parse_inputs(args.input, args.input_json)
        except (ValueError, json.JSONDecodeError) as exc:
            _emit({"ok": False, "pack_id": args.pack_id, "error": str(exc)}, as_json=False, text=f"error: {exc}")
            return 1
        text = _format_explain_steps(
            f"fractalpus catalog run {args.pack_id}",
            [
                f"Target repository root: {args.repo_root}",
                f"Parsed inputs: {json.dumps(inputs, sort_keys=True, default=str)}",
                f"Execution mode: {'dry-run (no side effects)' if args.dry_run else 'live'}",
                "Dispatch library pack entrypoint and emit receipt",
            ],
        )
        print(text)
        return 0
    from fractalpus.smartscripts.library import run_library_pack

    try:
        inputs = _parse_inputs(args.input, args.input_json)
        receipt = run_library_pack(
            args.pack_id,
            repo_root=args.repo_root,
            inputs=inputs,
            dry_run=bool(args.dry_run),
        )
    except (KeyError, ValueError, TypeError, PermissionError, RuntimeError, OSError) as exc:
        err = {"ok": False, "pack_id": args.pack_id, "error": f"{type(exc).__name__}: {exc}"}
        _emit(err, as_json=bool(args.json), text=f"error: {exc}")
        return 1
    _emit(receipt, as_json=bool(args.json), text=receipt.get("markdown") or receipt.get("summary") or "")
    return 0 if receipt.get("ok") else 1


def _cmd_materialize(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts.library import materialize_library_packs

    pack_ids = list(args.pack) if args.pack else None
    result = materialize_library_packs(
        repo_root=args.repo_root,
        pack_ids=pack_ids,
        category=args.category,
    )
    text = (
        f"Materialized {result['materialized_count']} pack(s) into {result['store_dir']} "
        f"(ok={result['ok']})"
    )
    _emit(result, as_json=bool(args.json), text=text)
    return 0 if result.get("ok") else 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts.library import doctor_library_packs

    report = doctor_library_packs()
    text = (
        f"catalog doctor: checked={report['checked_count']} "
        f"errors={len(report['errors'])} ok={report['ok']}"
    )
    _emit(report, as_json=bool(args.json), text=text)
    return 0 if report.get("ok") else 1


def cmd_catalog(args: argparse.Namespace) -> int:
    handler = getattr(args, "catalog_handler", None)
    if callable(handler):
        return int(handler(args))
    if not getattr(args, "catalog_action", None):
        return _cmd_list(args)
    print("usage: fractalpus catalog {list,search,inspect,run,materialize,doctor}", file=sys.stderr)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "catalog",
        help="Discover, inspect, run, materialize, and verify SmartScript library packs.",
    )
    p.add_argument("--json", action="store_true", help="Emit JSON output.")
    p.set_defaults(func=cmd_catalog, category=None, tag=None, explain=False)
    sub = p.add_subparsers(dest="catalog_action")

    p_list = sub.add_parser("list", help="List discovered SmartScript packs.")
    p_list.add_argument("--category", default=None, help="Filter by category.")
    p_list.add_argument("--tag", default=None, help="Filter by tag.")
    p_list.add_argument("--explain", action="store_true", help="Show a human-readable step preview in text mode.")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_list.set_defaults(catalog_handler=_cmd_list)

    p_search = sub.add_parser("search", help="Search SmartScript packs by substring query.")
    p_search.add_argument("query", help="Case-insensitive search query.")
    p_search.add_argument("--explain", action="store_true", help="Show a human-readable step preview in text mode.")
    p_search.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_search.set_defaults(catalog_handler=_cmd_search)

    p_inspect = sub.add_parser("inspect", help="Inspect a SmartScript pack.")
    p_inspect.add_argument("pack_id", help="Pack ID to inspect.")
    p_inspect.add_argument("--explain", action="store_true", help="Show a human-readable step preview in text mode.")
    p_inspect.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_inspect.set_defaults(catalog_handler=_cmd_inspect)

    p_run = sub.add_parser("run", help="Run a SmartScript pack locally.")
    p_run.add_argument("pack_id", help="Pack ID to run.")
    p_run.add_argument("--repo-root", default=".", help="Target repository root.")
    p_run.add_argument("--input", action="append", default=[], metavar="K=V", help="Input key=value pair.")
    p_run.add_argument("--input-json", default=None, help="JSON object of inputs.")
    p_run.add_argument("--dry-run", action="store_true", help="Preview execution without side effects.")
    p_run.add_argument("--explain", action="store_true", help="Show a human-readable step preview without running.")
    p_run.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_run.set_defaults(catalog_handler=_cmd_run)

    p_mat = sub.add_parser("materialize", help="Materialize SHA-256-sealed packs into .ops/smartscripts/.")
    p_mat.add_argument("--repo-root", default=".", help="Target repository root.")
    p_mat.add_argument("--category", default=None, help="Filter by category.")
    p_mat.add_argument("--pack", action="append", default=[], help="Specific pack ID (repeatable).")
    p_mat.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_mat.set_defaults(catalog_handler=_cmd_materialize)

    p_doc = sub.add_parser("doctor", help="Validate all SmartScript pack manifests and entrypoints.")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_doc.set_defaults(catalog_handler=_cmd_doctor)

    return p


COMMAND_SPEC = CommandSpec(
    name="catalog",
    help="Discover, inspect, run, materialize, and verify SmartScript library packs.",
    register_parser=register_parser,
    handler=cmd_catalog,
    group="automation",
)
