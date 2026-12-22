#!/usr/bin/env python3
"""Compile scar pack or draft-actions JSON into pytest stubs and draft bench entries.

Pure-stdlib, deterministic, zero ``sys.path.insert``.
Never reads from or writes to ``frontier_holdout_pack.json``.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Any, Iterable, Sequence

HOLDOUT_PACK_NAME = "frontier_holdout_pack.json"
COMPILER_SCHEMA_VERSION = "1.0"
DEFAULT_STATUSES = ("open",)
DEFAULT_SEVERITIES = ("P0", "P1")
SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2}
SKIP_REASON = "draft scar regression stub \u2014 requires human/PR review"

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_]+")


def is_holdout_path(path: Path) -> bool:
    """Return True if *path* (raw or resolved) references the holdout pack."""
    target = HOLDOUT_PACK_NAME.lower()
    candidates = [path]
    try:
        candidates.append(path.expanduser().resolve(strict=False))
    except OSError:
        pass
    for candidate in candidates:
        if candidate.name.lower() == target:
            return True
        if any(part.lower() == target for part in candidate.parts):
            return True
    return False


def _sanitize_identifier(raw_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", raw_id.strip()).strip("_").lower()
    return cleaned or "unknown"


def _normalize_str_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if item is not None and str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _normalize_action(action: dict[str, Any]) -> dict[str, Any]:
    """Normalize a draft-action dict into a scar dict."""
    scar_id = str(action.get("scar_id") or action.get("id") or "").strip()
    if not scar_id:
        raise ValueError("draft action missing 'scar_id' (or 'id')")
    return {
        "id": scar_id,
        "status": str(action.get("status") or "open").strip().lower(),
        "severity": str(action.get("severity") or "").strip().upper(),
        "source_pr": action.get("source_pr"),
        "verdict": str(action.get("verdict") or "").strip(),
        "title": str(action.get("title") or action.get("summary") or f"Scar {scar_id}").strip(),
        "counterexample": str(action.get("counterexample") or "").strip(),
        "expected_behavior": str(action.get("expected_behavior") or "").strip(),
        "category": str(action.get("category") or "general").strip(),
        "affected_paths": _normalize_str_list(action.get("affected_paths")),
    }


def _normalize_scar(record: dict[str, Any]) -> dict[str, Any]:
    scar_id = str(record.get("id") or record.get("scar_id") or "").strip()
    if not scar_id:
        raise ValueError("scar record missing 'id' (or 'scar_id')")
    return {
        "id": scar_id,
        "status": str(record.get("status") or "open").strip().lower(),
        "severity": str(record.get("severity") or "").strip().upper(),
        "source_pr": record.get("source_pr"),
        "verdict": str(record.get("verdict") or "").strip(),
        "title": str(record.get("title") or record.get("summary") or f"Scar {scar_id}").strip(),
        "counterexample": str(record.get("counterexample") or "").strip(),
        "expected_behavior": str(record.get("expected_behavior") or "").strip(),
        "category": str(record.get("category") or "general").strip(),
        "affected_paths": _normalize_str_list(record.get("affected_paths")),
    }


def load_scars(input_path: Path) -> list[dict[str, Any]]:
    """Load scars from a scar pack JSON or a draft-actions JSON file."""
    if is_holdout_path(input_path):
        raise ValueError(f"Refusing to read holdout pack: {input_path}")
    raw_text = input_path.read_text(encoding="utf-8")
    payload = json.loads(raw_text)

    if isinstance(payload, list):
        return [_normalize_scar(item) for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        if "actions" in payload and isinstance(payload["actions"], list):
            return [
                _normalize_action(item)
                for item in payload["actions"]
                if isinstance(item, dict)
            ]
        if "records" in payload and isinstance(payload["records"], list):
            return [
                _normalize_scar(item)
                for item in payload["records"]
                if isinstance(item, dict)
            ]
    raise ValueError(
        "Input JSON must be a list of scars, {'records': [...]}, or {'actions': [...]}"
    )


def filter_scars(
    scars: Iterable[dict[str, Any]],
    *,
    severities: Sequence[str] = DEFAULT_SEVERITIES,
    statuses: Sequence[str] = DEFAULT_STATUSES,
) -> list[dict[str, Any]]:
    """Filter scars by severity and status, dedupe by id, and sort deterministically."""
    allowed_sev = {s.strip().upper() for s in severities if s.strip()}
    allowed_stat = {s.strip().lower() for s in statuses if s.strip()}

    seen: dict[str, dict[str, Any]] = {}
    for scar in scars:
        scar_id = str(scar.get("id") or "").strip()
        if not scar_id:
            continue
        severity = str(scar.get("severity") or "").strip().upper()
        status = str(scar.get("status") or "").strip().lower()
        if allowed_sev and severity not in allowed_sev:
            continue
        if allowed_stat and status not in allowed_stat:
            continue
        if scar_id not in seen:
            seen[scar_id] = scar

    return sorted(
        seen.values(),
        key=lambda s: (
            SEVERITY_RANK.get(str(s.get("severity") or "").upper(), 99),
            str(s.get("id") or ""),
        ),
    )


def render_pytest_stub(scar: dict[str, Any]) -> str:
    """Render a deterministic, AST-validated pytest regression stub for *scar*."""
    scar_id = str(scar.get("id") or "").strip()
    if not scar_id:
        raise ValueError("scar missing 'id'")
    func_suffix = _sanitize_identifier(scar_id)
    title = str(scar.get("title") or "")
    counterexample = str(scar.get("counterexample") or "")
    expected_behavior = str(scar.get("expected_behavior") or "")
    affected_paths = _normalize_str_list(scar.get("affected_paths"))

    doc_payload = "\n".join(
        [
            f"Scar: {scar_id}",
            f"Title: {title}",
            f"Counterexample: {counterexample}",
            f"Expected behavior: {expected_behavior}",
            f"Affected paths: {', '.join(affected_paths)}",
        ]
    )
    doc_literal = repr(doc_payload)
    fail_msg = repr(f"Unimplemented regression stub for scar {scar_id}: {title}")

    source = (
        f'"""Draft pytest regression stub for scar {scar_id}."""\n'
        "\n"
        "import pytest\n"
        "\n"
        "\n"
        f"@pytest.mark.skip(reason={SKIP_REASON!r})\n"
        f"def test_scar_{func_suffix}() -> None:\n"
        f"    {doc_literal}\n"
        f"    assert False, {fail_msg}\n"
    )
    try:
        ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(f"Generated invalid pytest stub for scar {scar_id}: {exc}") from exc
    return source


def compile_draft_bench_entry(scar: dict[str, Any]) -> dict[str, Any]:
    """Compile a scar dict into a draft scar eval benchmark entry."""
    scar_id = str(scar.get("id") or "").strip()
    if not scar_id:
        raise ValueError("scar missing 'id'")
    return {
        "schema_version": COMPILER_SCHEMA_VERSION,
        "id": scar_id,
        "scar_id": scar_id,
        "severity": str(scar.get("severity") or "").strip().upper(),
        "status": str(scar.get("status") or "open").strip().lower(),
        "category": str(scar.get("category") or "general").strip(),
        "title": str(scar.get("title") or "").strip(),
        "counterexample": str(scar.get("counterexample") or "").strip(),
        "expected_behavior": str(scar.get("expected_behavior") or "").strip(),
        "affected_paths": _normalize_str_list(scar.get("affected_paths")),
        "source_pr": scar.get("source_pr"),
        "verdict": str(scar.get("verdict") or "").strip(),
        "draft": True,
        "requires_human_review": True,
    }


def compile_scars(
    scars: Iterable[dict[str, Any]],
    *,
    stubs_dir: Path | None = None,
    bench_out: Path | None = None,
    dry_run: bool = True,
    overwrite: bool = False,
    severities: Sequence[str] = DEFAULT_SEVERITIES,
    statuses: Sequence[str] = DEFAULT_STATUSES,
) -> dict[str, Any]:
    """Compile scars into a deterministic plan and optionally write outputs."""
    if stubs_dir is not None and is_holdout_path(stubs_dir):
        raise ValueError(f"Refusing holdout path for stubs_dir: {stubs_dir}")
    if bench_out is not None and is_holdout_path(bench_out):
        raise ValueError(f"Refusing holdout path for bench_out: {bench_out}")

    selected = filter_scars(scars, severities=severities, statuses=statuses)
    stubs: list[dict[str, Any]] = []
    bench_entries: list[dict[str, Any]] = []

    if not dry_run and stubs_dir is not None:
        stubs_dir.mkdir(parents=True, exist_ok=True)

    for scar in selected:
        scar_id = str(scar["id"])
        severity = str(scar.get("severity") or "").strip().upper()
        content = render_pytest_stub(scar)
        filename = f"test_scar_{_sanitize_identifier(scar_id)}.py"
        target_path = (stubs_dir / filename) if stubs_dir is not None else Path(filename)

        if dry_run or stubs_dir is None:
            status = "planned"
        elif target_path.exists() and not overwrite:
            status = "skipped_exists"
        else:
            target_path.write_text(content, encoding="utf-8")
            status = "written"

        stubs.append(
            {
                "scar_id": scar_id,
                "severity": severity,
                "target_path": str(target_path),
                "status": status,
                "content": content,
            }
        )
        bench_entries.append(compile_draft_bench_entry(scar))

    if not dry_run and bench_out is not None:
        bench_out.parent.mkdir(parents=True, exist_ok=True)
        bench_out.write_text(
            json.dumps(
                {
                    "schema_version": COMPILER_SCHEMA_VERSION,
                    "count": len(bench_entries),
                    "entries": bench_entries,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

    return {
        "schema_version": COMPILER_SCHEMA_VERSION,
        "dry_run": dry_run,
        "count": len(selected),
        "stubs": stubs,
        "bench_entries": bench_entries,
    }


def _parse_csv(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compile scar packs or draft-actions JSON into pytest stubs and draft bench entries.",
        allow_abbrev=False,
    )
    parser.add_argument("--input", required=True, type=Path, help="Input scar pack or draft-actions JSON.")
    parser.add_argument("--stubs-dir", type=Path, default=None, help="Directory for generated pytest stubs.")
    parser.add_argument("--bench-out", type=Path, default=None, help="Output path for draft bench entries JSON.")
    parser.add_argument("--statuses", default=",".join(DEFAULT_STATUSES), help="Comma-separated allowed statuses.")
    parser.add_argument("--severities", default=",".join(DEFAULT_SEVERITIES), help="Comma-separated allowed severities.")
    parser.add_argument("--dry-run", action="store_true", help="Plan only without writing files (default).")
    parser.add_argument("--write", action="store_true", help="Write stub files and bench output JSON.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing stub files when writing.")
    args = parser.parse_args(argv)

    dry_run = not args.write or args.dry_run
    try:
        scars = load_scars(args.input)
        plan = compile_scars(
            scars,
            stubs_dir=args.stubs_dir,
            bench_out=args.bench_out,
            dry_run=dry_run,
            overwrite=args.overwrite,
            severities=_parse_csv(args.severities),
            statuses=_parse_csv(args.statuses),
        )
    except (FileNotFoundError, json.JSONDecodeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(plan, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
