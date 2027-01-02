"""Self-registering CLI command cell: ``fractalpus smartscripts-preflight``.

Fast local timing and integrity preflight for SmartScript manifests and core
``fractalpus.smartscripts`` module imports. Keeps all ``fractalpus.smartscripts``
imports lazy inside handlers to preserve the sterile import gate.
"""

from __future__ import annotations

import argparse
import difflib
import importlib
import json
import math
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

_DEFAULT_MANIFEST_CANDIDATES: tuple[str, ...] = (
    "fractalpus/smartscripts/library",
    "fractalpus/smartscripts",
    ".ops/smartscripts",
)

_DEFAULT_IMPORT_TARGETS: tuple[str, ...] = (
    "fractalpus.smartscripts",
    "fractalpus.smartscripts.base",
    "fractalpus.smartscripts.runtime",
    "fractalpus.smartscripts.pack_loader",
)

_MANIFEST_SUFFIXES: tuple[str, ...] = (".json", ".toml")


def _safe_duration_ms(start: float, end: float) -> float:
    elapsed_ms = (end - start) * 1000.0
    if not math.isfinite(elapsed_ms) or elapsed_ms < 0.0:
        return 0.0
    return round(elapsed_ms, 3)


def _discover_manifest_dirs(repo_root: Path, override_dir: str | None) -> list[Path]:
    if override_dir:
        return [Path(override_dir)]
    found: list[Path] = []
    for rel in _DEFAULT_MANIFEST_CANDIDATES:
        candidate = repo_root / rel
        if candidate.is_dir():
            found.append(candidate)
    return found


def _collect_manifest_files(dirs: list[Path]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if path.is_file() and path.suffix.lower() in _MANIFEST_SUFFIXES:
                resolved = path.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    files.append(path)
    return files


def _check_manifest_file(path: Path, repo_root: Path) -> dict[str, Any]:
    start = time.perf_counter()
    try:
        rel_label = str(path.relative_to(repo_root))
    except ValueError:
        rel_label = str(path)

    status = "pass"
    detail = "valid manifest"
    remediation = ""

    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        return {
            "kind": "manifest",
            "target": rel_label,
            "status": "fail",
            "duration_ms": _safe_duration_ms(start, time.perf_counter()),
            "detail": f"unreadable file: {exc}",
            "remediation": f"Verify read permissions and path for {rel_label}.",
        }

    if not raw_bytes.strip():
        return {
            "kind": "manifest",
            "target": rel_label,
            "status": "fail",
            "duration_ms": _safe_duration_ms(start, time.perf_counter()),
            "detail": "manifest file is empty",
            "remediation": f"Populate {rel_label} with valid manifest content or remove it.",
        }

    suffix = path.suffix.lower()
    parsed: Any = None
    if suffix == ".json":
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            status = "fail"
            detail = f"invalid JSON: {exc}"
            remediation = f"Fix JSON syntax errors in {rel_label}."
    elif suffix == ".toml":
        if tomllib is None:
            status = "warn"
            detail = "tomllib unavailable on Python < 3.11; skipped TOML parse"
            remediation = "Run on Python 3.11+ to validate TOML manifests."
        else:
            try:
                parsed = tomllib.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                status = "fail"
                detail = f"invalid TOML: {exc}"
                remediation = f"Fix TOML syntax errors in {rel_label}."

    if status == "pass" and isinstance(parsed, dict):
        has_identity = bool(parsed.get("name") or parsed.get("id"))
        if not has_identity:
            status = "warn"
            detail = "parsed successfully, missing 'name' or 'id' key"
            remediation = f"Add a 'name' or 'id' field to {rel_label}."

    return {
        "kind": "manifest",
        "target": rel_label,
        "status": status,
        "duration_ms": _safe_duration_ms(start, time.perf_counter()),
        "detail": detail,
        "remediation": remediation,
    }


def check_manifests(
    repo_root: Path,
    manifests_dir: str | None = None,
) -> list[dict[str, Any]]:
    """Discover and validate SmartScript manifest files under ``repo_root``."""
    dirs = _discover_manifest_dirs(repo_root, manifests_dir)
    if not dirs:
        return [
            {
                "kind": "manifest",
                "target": str(manifests_dir or repo_root),
                "status": "warn",
                "duration_ms": 0.0,
                "detail": "no SmartScript manifest directory found",
                "remediation": "Pass --manifests-dir PATH or add SmartScript manifests.",
            }
        ]

    if manifests_dir and not dirs[0].is_dir():
        return [
            {
                "kind": "manifest",
                "target": str(dirs[0]),
                "status": "warn",
                "duration_ms": 0.0,
                "detail": "manifest directory does not exist",
                "remediation": f"Create {dirs[0]} or pass a valid --manifests-dir.",
            }
        ]

    files = _collect_manifest_files(dirs)
    if not files:
        return [
            {
                "kind": "manifest",
                "target": str(dirs[0]),
                "status": "warn",
                "duration_ms": 0.0,
                "detail": "no .json or .toml manifest files found",
                "remediation": f"Add SmartScript manifests to {dirs[0]}.",
            }
        ]

    return [_check_manifest_file(path, repo_root) for path in files]


def check_imports(
    targets: tuple[str, ...] = _DEFAULT_IMPORT_TARGETS,
) -> list[dict[str, Any]]:
    """Probe lazy import health and measured load time for target modules."""
    results: list[dict[str, Any]] = []
    for module_name in targets:
        start = time.perf_counter()
        try:
            importlib.import_module(module_name)
        except Exception as exc:  # noqa: BLE001 - report any import failure cleanly
            results.append(
                {
                    "kind": "import",
                    "target": module_name,
                    "status": "fail",
                    "duration_ms": _safe_duration_ms(start, time.perf_counter()),
                    "detail": f"{type(exc).__name__}: {exc}",
                    "remediation": f"Fix import error in {module_name}.",
                }
            )
        else:
            results.append(
                {
                    "kind": "import",
                    "target": module_name,
                    "status": "pass",
                    "duration_ms": _safe_duration_ms(start, time.perf_counter()),
                    "detail": "imported cleanly",
                    "remediation": "",
                }
            )
    return results


def _parse_input_pairs(pairs: Sequence[str]) -> tuple[dict[str, str], list[str]]:
    """Parse repeatable ``K=V`` CLI input pairs, returning ``(values, errors)``."""
    parsed: dict[str, str] = {}
    errors: list[str] = []
    for item in pairs:
        if "=" not in item:
            errors.append(f"invalid --input {item!r}: expected K=V format")
            continue
        key, val = item.split("=", 1)
        clean_key = key.strip()
        if not clean_key:
            errors.append(f"invalid --input {item!r}: key cannot be empty")
            continue
        parsed[clean_key] = val
    return parsed, errors


def _normalize_input_schema(schema: Any) -> list[dict[str, Any]]:
    """Normalize list-style, JSON-Schema, or mapping ``input_schema`` definitions."""
    normalized: list[dict[str, Any]] = []
    if isinstance(schema, list):
        for item in schema:
            if not isinstance(item, Mapping):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            normalized.append(
                {
                    "name": name,
                    "type": str(item.get("type") or "any"),
                    "required": bool(item.get("required", False)),
                }
            )
    elif isinstance(schema, Mapping):
        if isinstance(schema.get("properties"), Mapping):
            req_names = {
                str(r).strip()
                for r in (schema.get("required") or [])
                if str(r).strip()
            }
            for raw_name, meta in schema["properties"].items():
                name = str(raw_name).strip()
                if not name:
                    continue
                meta_map = meta if isinstance(meta, Mapping) else {}
                normalized.append(
                    {
                        "name": name,
                        "type": str(meta_map.get("type") or "any"),
                        "required": name in req_names,
                    }
                )
        else:
            for raw_name, meta in schema.items():
                name = str(raw_name).strip()
                if not name:
                    continue
                if isinstance(meta, Mapping):
                    normalized.append(
                        {
                            "name": name,
                            "type": str(meta.get("type") or "any"),
                            "required": bool(meta.get("required", False)),
                        }
                    )
                else:
                    normalized.append(
                        {
                            "name": name,
                            "type": str(meta or "any"),
                            "required": False,
                        }
                    )
    return normalized


def _load_manifest_dict(path: Path) -> dict[str, Any] | None:
    suffix = path.suffix.lower()
    try:
        text = path.read_text(encoding="utf-8")
        if suffix == ".json":
            data = json.loads(text)
            return data if isinstance(data, dict) else None
        if suffix == ".toml" and tomllib is not None:
            data = tomllib.loads(text)
            return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return None


def _resolve_target_schema(
    target_skill: str,
    *,
    repo_root: Path,
    manifests_dir: str | None = None,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Resolve declared input schema for ``target_skill`` from manifests or library."""
    needle = target_skill.strip()
    dirs = _discover_manifest_dirs(repo_root, manifests_dir)
    for path in _collect_manifest_files(dirs):
        data = _load_manifest_dict(path)
        if not data:
            continue
        identities = {
            str(data.get("id") or "").strip(),
            str(data.get("name") or "").strip(),
        }
        if needle in identities:
            return _normalize_input_schema(data.get("input_schema")), str(path)

    try:
        from fractalpus.smartscripts.library import inspect_library_pack

        spec = inspect_library_pack(needle)
    except (KeyError, ImportError, OSError, ValueError):
        return None, None
    return _normalize_input_schema(spec.get("input_schema")), f"library:{needle}"


def validate_inputs_for_skill(
    target_skill: str,
    raw_inputs: Sequence[str],
    *,
    repo_root: Path,
    manifests_dir: str | None = None,
) -> dict[str, Any]:
    """Validate ``--input K=V`` pairs against a SmartScript's declared input schema."""
    start = time.perf_counter()
    provided, parse_errors = _parse_input_pairs(raw_inputs)
    if parse_errors:
        return {
            "kind": "input",
            "target": target_skill,
            "status": "fail",
            "duration_ms": _safe_duration_ms(start, time.perf_counter()),
            "detail": "; ".join(parse_errors),
            "remediation": "Pass each input using --input key=value (for example: --input repo_root=.).",
            "missing_required": [],
            "unknown_keys": [],
            "suggestions": {},
            "valid_keys": [],
            "required_keys": [],
            "optional_keys": [],
            "provided_keys": sorted(provided),
        }

    schema, source = _resolve_target_schema(
        target_skill,
        repo_root=repo_root,
        manifests_dir=manifests_dir,
    )
    if schema is None:
        return {
            "kind": "input",
            "target": target_skill,
            "status": "fail",
            "duration_ms": _safe_duration_ms(start, time.perf_counter()),
            "detail": f"unknown SmartScript {target_skill!r}: cannot validate inputs",
            "remediation": "Run `fractalpus catalog list` to inspect valid SmartScript IDs or pass --manifests-dir.",
            "missing_required": [],
            "unknown_keys": [],
            "suggestions": {},
            "valid_keys": [],
            "required_keys": [],
            "optional_keys": [],
            "provided_keys": sorted(provided),
        }

    required_keys = [p["name"] for p in schema if p["required"]]
    optional_keys = [p["name"] for p in schema if not p["required"]]
    valid_keys = [*required_keys, *optional_keys]
    valid_key_set = set(valid_keys)

    missing_required = [
        key
        for key in required_keys
        if key not in provided or not str(provided[key]).strip()
    ]
    unknown_keys = sorted(key for key in provided if key not in valid_key_set)
    suggestions: dict[str, str] = {}
    for bad_key in unknown_keys:
        matches = difflib.get_close_matches(bad_key, valid_keys, n=1, cutoff=0.5)
        if matches:
            suggestions[bad_key] = matches[0]

    problems: list[str] = []
    remediations: list[str] = []
    if missing_required:
        miss_list = ", ".join(missing_required)
        problems.append(f"missing required input(s): {miss_list}")
        add_flags = " ".join(f"--input {k}=<{k}>" for k in missing_required)
        remediations.append(f"Provide missing required input(s): {add_flags}")
    if unknown_keys:
        unk_parts: list[str] = []
        for bad_key in unknown_keys:
            suggestion = suggestions.get(bad_key)
            if suggestion:
                unk_parts.append(f"{bad_key} (did you mean {suggestion!r}?)")
                remediations.append(f"Replace unknown key --input {bad_key}=... with --input {suggestion}=...")
            else:
                unk_parts.append(bad_key)
        problems.append(f"unknown input(s): {', '.join(unk_parts)}")
        valid_text = ", ".join(valid_keys) if valid_keys else "none"
        remediations.append(f"Valid input keys for {target_skill}: {valid_text}")

    if problems:
        return {
            "kind": "input",
            "target": target_skill,
            "status": "fail",
            "duration_ms": _safe_duration_ms(start, time.perf_counter()),
            "detail": "; ".join(problems),
            "remediation": "; ".join(remediations),
            "schema_source": source,
            "missing_required": missing_required,
            "unknown_keys": unknown_keys,
            "suggestions": suggestions,
            "valid_keys": valid_keys,
            "required_keys": required_keys,
            "optional_keys": optional_keys,
            "provided_keys": sorted(provided),
        }

    return {
        "kind": "input",
        "target": target_skill,
        "status": "pass",
        "duration_ms": _safe_duration_ms(start, time.perf_counter()),
        "detail": f"inputs valid for {target_skill} (provided={len(provided)}, required={len(required_keys)})",
        "remediation": "",
        "schema_source": source,
        "missing_required": [],
        "unknown_keys": [],
        "suggestions": {},
        "valid_keys": valid_keys,
        "required_keys": required_keys,
        "optional_keys": optional_keys,
        "provided_keys": sorted(provided),
    }


def _compute_overall_verdict(checks: list[dict[str, Any]]) -> str:
    statuses = {c.get("status") for c in checks}
    if "fail" in statuses:
        return "fail"
    if "warn" in statuses:
        return "warn"
    return "pass"


def run_preflight(
    *,
    repo_root: Path | None = None,
    manifests_dir: str | None = None,
    skip_imports: bool = False,
    import_targets: tuple[str, ...] = _DEFAULT_IMPORT_TARGETS,
    target_skill: str | None = None,
    inputs: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run SmartScripts preflight checks and return a structured report."""
    root = (repo_root or Path.cwd()).resolve()
    total_start = time.perf_counter()

    manifest_checks = check_manifests(root, manifests_dir=manifests_dir)
    import_checks = [] if skip_imports else check_imports(targets=import_targets)
    input_checks: list[dict[str, Any]] = []
    raw_inputs = list(inputs or ())
    if target_skill:
        input_checks.append(
            validate_inputs_for_skill(
                target_skill,
                raw_inputs,
                repo_root=root,
                manifests_dir=manifests_dir,
            )
        )
    elif raw_inputs:
        input_checks.append(
            {
                "kind": "input",
                "target": "<unspecified>",
                "status": "fail",
                "duration_ms": 0.0,
                "detail": "--input was provided without --skill <pack_id>",
                "remediation": "Specify --skill <pack_id> alongside --input K=V to validate against its schema.",
            }
        )
    checks = [*manifest_checks, *import_checks, *input_checks]

    verdict = _compute_overall_verdict(checks)
    total_duration_ms = _safe_duration_ms(total_start, time.perf_counter())

    report: dict[str, Any] = {
        "schema_version": "1.0",
        "command": "smartscripts-preflight",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "repo_root": str(root),
        "verdict": verdict,
        "skip_imports": bool(skip_imports),
        "total_duration_ms": total_duration_ms,
        "manifest_count": len(manifest_checks),
        "import_count": len(import_checks),
        "counts": {
            "pass": sum(1 for c in checks if c["status"] == "pass"),
            "warn": sum(1 for c in checks if c["status"] == "warn"),
            "fail": sum(1 for c in checks if c["status"] == "fail"),
        },
        "checks": checks,
    }
    if input_checks:
        report["input_validation"] = input_checks[0]
    return report


def _format_human(report: dict[str, Any]) -> str:
    verdict = str(report["verdict"]).upper()
    lines = [
        (
            f"smartscripts-preflight: {verdict} "
            f"({report['total_duration_ms']:.3f} ms)"
        ),
        (
            f"manifests={report['manifest_count']} imports={report['import_count']} "
            f"pass={report['counts']['pass']} warn={report['counts']['warn']} "
            f"fail={report['counts']['fail']}"
        ),
    ]
    remediations: list[str] = []
    for check in report["checks"]:
        st = str(check["status"]).upper()
        lines.append(
            f"  [{st}] {check['kind']}:{check['target']} "
            f"({check['duration_ms']:.3f} ms) - {check['detail']}"
        )
        rem = str(check.get("remediation") or "").strip()
        if rem and check["status"] in {"warn", "fail"}:
            remediations.append(f"  - {rem}")
    if remediations:
        lines.append("Remediation:")
        lines.extend(remediations)
    return "\n".join(lines)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``smartscripts-preflight`` CLI subcommand."""
    parser = subparsers.add_parser(
        "smartscripts-preflight",
        help="Run fast local timing and integrity preflight checks for SmartScripts.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Optional override repository root directory (defaults to cwd).",
    )
    parser.add_argument(
        "--manifests-dir",
        default=None,
        help="Optional override directory to scan for SmartScript manifests.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Treat warn verdicts as exit code 1.",
    )
    parser.add_argument(
        "--skip-imports",
        action="store_true",
        help="Skip lazy import health probes.",
    )
    parser.add_argument(
        "--skill",
        "--pack",
        dest="target_skill",
        default=None,
        help="Target SmartScript ID/name to validate --input K=V arguments against.",
    )
    parser.add_argument(
        "--input",
        action="append",
        default=[],
        metavar="K=V",
        help="Input key=value pair to validate pre-dispatch (repeatable).",
    )
    parser.set_defaults(func=cmd_smartscripts_preflight)
    return parser


def cmd_smartscripts_preflight(args: argparse.Namespace) -> int:
    """Execute ``fractalpus smartscripts-preflight``."""
    repo_root = Path(args.repo_root) if args.repo_root else Path.cwd()
    report = run_preflight(
        repo_root=repo_root,
        manifests_dir=args.manifests_dir,
        skip_imports=bool(args.skip_imports),
        target_skill=getattr(args, "target_skill", None),
        inputs=getattr(args, "input", None),
    )
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_format_human(report))

    verdict = report["verdict"]
    if verdict == "fail":
        return 1
    if verdict == "warn" and args.strict:
        return 1
    return 0


COMMAND_SPEC = CommandSpec(
    name="smartscripts-preflight",
    help="Run fast local timing and integrity preflight checks for SmartScripts.",
    register_parser=register_parser,
    handler=cmd_smartscripts_preflight,
    group="smartscripts",
)
